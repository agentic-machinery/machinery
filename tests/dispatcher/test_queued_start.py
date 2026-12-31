"""A queued start with real dispatch processes (#2996); the queue's own rules are in tests/orchestration."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.dispatcher import queue, worker
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from tests.dispatcher.conftest import run_git
from tests.dispatcher.test_core import classification as classification
from tests.dispatcher.test_core import private_repos as private_repos
from tests.dispatcher.test_core import spec as spec
from tests.dispatcher.test_core_admission import write_scaler as write_scaler
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.wait_helpers import wait_until


@pytest.fixture
def host(sandbox):
    """The sandbox with its write-worker limit in a file, so a waiting process sees it change."""
    path = sandbox.repo / "lu_machinery/config/admission_limits.json"
    sandbox.env.pop("DISPATCH_MAX_LIVE_WRITE_WORKERS", None)

    def limit(writers):
        limits = json.loads(path.read_text())
        limits["admission"].update(max_live_write_workers=writers, min_meter_launch_interval_s=0.0)
        limits["admission"]["memory_psi"]["max_sample_age_s"] = 1.0  # with the interval, how soon a start tries again
        path.write_text(json.dumps(limits))

    limit(0)
    sandbox.limit = limit
    yield sandbox
    for ticket in (sandbox.tasks / "admission-queue").glob("*.json"):
        sandbox.cli("cancel", json.loads(ticket.read_text())["task_id"])


def _submit(host, *flags):
    return host.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "workspace-write",
                    "--prompt", "-", *flags, stdin="literal final response")


def test_a_start_refused_at_the_write_limit_starts_by_itself_when_a_slot_frees(host):
    """Defect class: a start refused for host capacity is dropped, and nobody learns which limit it hit."""
    first = _submit(host)
    assert "queued at position 1 (limit hit: write_workers)" in first.stderr
    task_id, nonce = first.stdout.split()
    again = _submit(host)
    assert again.stdout == first.stdout and "already queued at position 1 (limit hit: write_workers)" in again.stderr
    waiting = json.loads(host.cli("status", task_id).stdout)
    assert (waiting["status"], waiting["run_nonce"], waiting["limits"]) == ("queued", nonce, ["write_workers"])
    assert not (host.tasks / f"{task_id}.json").exists()
    host.limit(2)
    record = host.settle((task_id, nonce), expected=1)
    assert record["status"] == "no_deliverable"  # the stub worker ran and commits nothing
    assert record["run_nonce"] == nonce and record["started_at"] and record.get("never_started_reason") is None
    wait_until(lambda: not list((host.tasks / "admission-queue").glob("*.json")))


def test_main_retry_can_create_probe_files_after_the_orderer_exits(host):
    """The detached retry uses the vanished turn's temp directory for its supervisor probe."""
    scratch = host.repo.parent / "turn"
    scratch.mkdir()
    (scratch / "brief").write_text("literal final response")
    # This host uses process fallback. Exercise a probe that honors the configured directory
    # even when it disappeared, instead of letting tempfile silently choose a second one.
    with (host.repo / "lu_machinery/dispatcher/admission.py").open("a") as overlay:
        overlay.write("""
_spawn = spawn_supervisor
def spawn_supervisor(*args, **kwargs):
    import tempfile
    with tempfile.TemporaryFile(dir=os.environ.get("TMPDIR")):
        return _spawn(*args, **kwargs)
""")
    host.tasks.mkdir(exist_ok=True)
    parent = host.tasks / "turn-orderer.json"
    turn = {"task_id": "turn-orderer", "run_nonce": "a" * 32, "orchestrator": {"stream": "epic:1"},
            "status": "running", "pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()}
    parent.write_text(json.dumps(turn))
    env = dict(host.env, TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch), LU_TASK_SCRATCH=str(scratch),
               LEARN_UKRAINIAN_DISPATCH_TASK_ID=turn["task_id"])
    result = subprocess.run(
        [host.python, "-I", "-m", "lu_machinery.dispatch", "dispatch", "--agent", "sol", "--model", "echo",
         "--mode", "workspace-write", "--server", "main", "--prompt-file", "brief"],
        cwd=scratch, env=env, text=True, capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    task, nonce = result.stdout.split()
    assert json.loads(host.cli("status", task).stdout)["status"] == "queued"
    parent.write_text(json.dumps({**turn, "status": "done"}))
    (scratch / "brief").unlink()
    scratch.rmdir()
    host.limit(1)
    record = json.loads(host.cli("wait", task, "--run-nonce", nonce, "--timeout", "20",
                                 "--poll-interval", "0.05", expected=1).stdout)
    assert record["status"] == "no_deliverable" and record["provider_started_at"], record.get("error")
    assert record["parent_run_nonce"] == turn["run_nonce"]
    assert not scratch.exists()


def test_the_ticket_of_a_waiting_start_has_a_card_and_no_words_of_its_brief(host):
    """Defect class: the ticket lacks the field from which a page takes the title, or keeps a heading of the brief."""
    host.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "workspace-write", "--prompt", "-",
             stdin="## How you work\n\nMore words.")
    [path] = (host.tasks / "admission-queue").glob("*.json")
    ticket = json.loads(path.read_text())
    assert ticket["ticket"] == "none" and "How you work" not in json.dumps(ticket)


@pytest.mark.parametrize(("brief", "options", "number"), [
    ("Card: #7", {}, "#7"),
    ("Card: #7", {"data_class": "private-test"}, None),
    ("Card: #7", {"input": ["notes.md"]}, None),
    ("Card: someone/unregistered#1", {}, None),
])
def test_the_ticket_names_the_issue_of_public_work_alone(brief, options, number):
    """Defect class: a waiting public start loses the card of its issue, so a page knows it only by its task id; or the
    ticket of private work, or of work that may turn out private, keeps it."""
    args = argparse.Namespace(**{"task_card": None, "data_class": None, "input": [], **options})
    public = next(repo for repo in load_fleet_repos().values() if repo.authorized_visibility == "public")
    assert queue._public_card(args, public.key, brief.encode()) == (f"{public.github}{number}" if number else None)


def test_a_start_pinned_to_an_account_joins_only_a_start_with_that_pin(host):
    """Defect class (F5 of #3346): dispatch drops the pin on its way to the queue, so a pinned start gets another run's id."""
    unpinned, pinned, alias = (_submit(host, *flags).stdout.split()
                               for flags in ((), ("--codex-account", "sub"), ("--codex-account", "a-sub")))
    assert unpinned != pinned == alias


def test_a_cancelled_queued_start_never_runs_and_its_waiting_process_ends(host):
    """Defect class: cancel cannot stop a queued job, or leaves its process polling for ever."""
    task_id, nonce = _submit(host).stdout.split()
    [ticket] = (json.loads(path.read_text()) for path in (host.tasks / "admission-queue").glob("*.json"))
    assert json.loads(host.cli("cancel", task_id).stdout)["status"] == "cancelled"
    host.limit(2)
    wait_until(lambda: worker._identity(ticket["pid"]) != ticket["process_start"])
    record = json.loads((host.tasks / f"{task_id}.json").read_text())
    assert (record["status"], record["run_nonce"]) == ("cancelled", nonce)


def park_owner_on_main(tasks, monkeypatch):
    """Keep the owner's waiter parked so the next dispatch reaches the free slot first."""
    _queue_with_parked_waiters(tasks, monkeypatch)
    owner = _queue_submit("owner", "--server", "main", priority="owner", priority_reason="urgent",
                          refusal=_capacity_refusal("write_workers"))
    assert queue.view(owner.ticket)["position"] == 1


@pytest.mark.parametrize("no_queue", [False, True], ids=["continued-branch", "no-queue"])
def test_expected_head_cannot_pass_an_owner_waiting_on_main(host, monkeypatch, no_queue):
    """A branch start without a reserved takeover takes a free slot before the owner can retry."""
    park_owner_on_main(host.tasks, monkeypatch)
    head = run_git(host.repo, "rev-parse", "main")
    run_git(host.remote, "branch", "paused", "main")
    host.limit(1)
    flags = ("--server", "main", "--branch", "paused", "--expected-head", head)
    if no_queue:
        refused = host.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "workspace-write",
                           "--prompt", "x", *flags, "--no-queue", expected=3)
        assert "queue_order" in refused.stderr and refused.stdout == ""
        assert [ticket["task_id"] for ticket in queue.tickets()] == ["owner"]
    else:
        task_id, nonce = _submit(host, *flags).stdout.split()
        waiting = json.loads(host.cli("status", task_id, "--run-nonce", nonce).stdout)
        assert waiting["status"] == "queued"
        assert (waiting["position"], waiting["limits"]) == (2, ["queue_order"])
        assert not (host.tasks / f"{task_id}.json").exists()
        host.cli("cancel", "owner")
        started = host.settle((task_id, nonce), expected=1)
        assert started["status"] == "no_deliverable" and started["worktree_start_sha"] == head


def test_queued_expected_head_refuses_a_branch_that_moved(host):
    """A queued retry drops the expected head and runs on a different commit."""
    head = run_git(host.repo, "rev-parse", "main")
    run_git(host.remote, "branch", "paused", "main")
    task_id, nonce = _submit(host, "--branch", "paused", "--expected-head", head).stdout.split()
    assert json.loads(host.cli("status", task_id).stdout)["status"] == "queued"
    run_git(host.repo, "commit", "--allow-empty", "-m", "advance branch")
    run_git(host.remote, "fetch", str(host.repo), "main:refs/heads/paused")
    host.limit(1)
    failed = json.loads(host.cli("wait", task_id, "--run-nonce", nonce, "--timeout", "15",
                                 "--poll-interval", "0.05", expected=1).stdout)
    assert failed["status"] == "failed" and "expected_head_mismatch" in failed["error"]
    assert failed["pid"] is None and failed["never_started_reason"]


@pytest.mark.parametrize("kind", ["immediate", "queued", "review", "worktree", "cancel"])
def test_caller_exit_during_setup_neither_loses_nor_duplicates_an_admitted_start(host, kind):
    """A tool timeout kills the caller's group after admission. Only explicit cancellation may stop the provider."""
    task = "admitted"
    record_path = host.tasks / f"{task}.json"
    ready, gate, starts = (host.repo.parent / name for name in ("ready", "gate", "starts"))
    # Stop inside worktree preparation, after the reservation has a path and before the supervisor exists.
    with (host.repo / "lu_machinery/dispatcher/git.py").open("a") as overlay:
        overlay.write(f"""
_create = create_worktree
def create_worktree(*args, **kwargs):
    import fcntl
    _create(*args, **kwargs)
    with open({str(gate)!r}) as lock:
        Path({str(ready)!r}).touch()
        fcntl.flock(lock, fcntl.LOCK_SH)
""")
    provider = host.repo / "lu_machinery/dispatcher/providers/codex.py"
    provider.write_text(provider.read_text().replace("def main():", f"""def main():
    with open({str(starts)!r}, "a") as launched:
        print(os.getpid(), file=launched)"""))
    flags = []
    prompt = "literal final response"
    if kind == "queued":
        flags = ["--mode", "workspace-write"]
    else:
        host.limit(2)
    if kind == "review":
        flags = ["--require-review-verdict", *host.review_target("echo")]
        prompt = ('{"schema_version":"code-review-findings.v1","overall":{"correctness":"correct",'
                  '"explanation":"No defects.","confidence":0.9,"review_complete":true},"findings":[]}')
    if kind == "worktree":
        flags = ["--worktree", str(host.repo / ".worktrees/dispatch/codex/own")]
    args = ["dispatch", "--agent", "sol", "--model", "echo", "--task-id", task, "--prompt", prompt, *flags]
    # The caller stays alive even when dispatch has returned a ticket already.
    caller = "import subprocess, sys; subprocess.run(sys.argv[1:], check=True); sys.stdin.read()"
    output = host.repo.parent / "answer"
    errors = host.repo.parent / "errors"
    with gate.open("w") as lock, output.open("w") as out, errors.open("w") as err:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with subprocess.Popen([host.python, "-c", caller, host.python, "lu_machinery/dispatch.py", *args],
                              cwd=host.repo, env=host.env, start_new_session=True,
                              stdin=subprocess.PIPE, stdout=out, stderr=err) as process:
            try:
                wait_until(lambda: process.poll() is not None or len(output.read_text().splitlines()) == 2, timeout=30)
                assert process.poll() is None, errors.read_text()
                if kind == "queued":
                    assert "queued at position" in errors.read_text()
                    host.limit(2)
                wait_until(ready.exists, timeout=30, message="worktree preparation")
                hold = json.loads(record_path.read_text())
                assert hold["status"] == "spawning" and hold["pid"] is None
                nonce = hold["run_nonce"]
                assert output.read_text().splitlines() == [task, nonce]
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        if kind == "cancel":
            host.cli("cancel", task, "--run-nonce", nonce)
        elif kind == "immediate":
            assert json.loads(host.cli("status", task).stdout)["status"] == "spawning"
            host.cli(*args, expected=2)
            assert json.loads(record_path.read_text())["run_nonce"] == nonce
    expected = {"cancel": "cancelled", "queued": "no_deliverable"}.get(kind, "done")
    result = json.loads(host.cli("wait", task, "--run-nonce", nonce, "--timeout", "20", "--poll-interval", "0.05",
                                 expected=int(expected != "done")).stdout)
    assert (result["status"], result["run_nonce"]) == (expected, nonce), result.get("returncode_reason")
    if kind == "cancel":
        assert not starts.exists()
    else:
        assert len(starts.read_text().splitlines()) == 1


def test_setup_refusal_before_tree_creation_keeps_the_announced_id_retryable(host):
    """A failed checkout discarded the announced hold and left the reason under an unrelated task id."""
    host.limit(2)
    permit = host.repo.parent / "permit"
    with (host.repo / "lu_machinery/dispatcher/git.py").open("a") as overlay:
        overlay.write(f"""
_create = create_worktree
def create_worktree(*args, **kwargs):
    if not Path({str(permit)!r}).exists():
        raise ValueError("checkout unavailable")
    return _create(*args, **kwargs)
""")
    args = ["dispatch", "--agent", "sol", "--model", "echo", "--task-id", "retry", "--prompt", "-"]
    refused = host.cli(*args, stdin="first", expected=2)
    task, nonce = refused.stdout.splitlines()
    assert task == "retry" and "checkout unavailable" in refused.stderr
    failed = json.loads(host.cli("status", task, "--run-nonce", nonce).stdout)
    assert (failed["status"], failed["never_started_reason"], failed["pid"]) == ("failed", "setup_refusal", None)
    assert "checkout unavailable" in failed["error"]
    permit.touch()
    second = host.cli(*args, stdin="first").stdout.splitlines()
    assert second[0] == task and second[1] != nonce
    assert host.settle(second)["status"] == "done"


def _isolated_queue(tmp_path, monkeypatch):
    return _queue_with_parked_waiters(tmp_path / "tasks", monkeypatch)


def _queue_with_parked_waiters(tasks, monkeypatch):
    """Real queue over a private task store without spawning external processes."""
    import io
    from types import SimpleNamespace

    from lu_machinery.orchestration import dead_worker_state, dispatch_isolation

    tasks.mkdir(exist_ok=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    spawned = []

    class _Pipe(io.BytesIO):
        def close(self) -> None:
            self.sent = self.getvalue()
            super().close()

    def spawn(_cmd, **_kwargs):
        proc = SimpleNamespace(pid=os.getpid(), stdin=_Pipe())
        spawned.append(proc)
        return proc, None

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    return SimpleNamespace(tasks=tasks, spawned=spawned)


def _queue_submit(task_id, *flags, brief=b"work", mode="workspace-write", refusal=None,
                  priority=None, priority_reason=None, priority_inherited=False,
                  meter=None, keeps_line=True, decision=None):
    from lu_machinery.dispatcher import admission, cli, store
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration import dispatch_admission as adm

    argv = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", mode,
            "--task-id", task_id, "--prompt", brief.decode(), *flags]
    args = cli.build_parser().parse_args(argv)
    resolved_priority = priority if priority is not None else getattr(args, "priority", None)
    resolved_reason = priority_reason if priority_reason is not None else getattr(args, "priority_reason", None)
    submission = queue.Submission(argv)
    try:
        submission.bind(
            args, "codex", "public", task_id, brief,
            priority=resolved_priority, priority_reason=resolved_reason, priority_inherited=priority_inherited,
        )
        with admission.record_refusal(args, "codex", StartRefusal.CAPACITY, submission=submission,
                                      refusal_reason=store.RefusalReason.HOST_CAPACITY):
            submission.arrive(args, "codex", decision)
            submission.confirmed(decision, "a", keeps_line=keeps_line)
            if refusal is not None:
                raise refusal
            with submission.publishing("main" if decision is None else decision.server, meter):
                owner = adm.new_admission_hold(submission.run_nonce or "own")
                hold = {
                    "schema_version": 2, "task_id": task_id, "status": "spawning", "agent": "codex",
                    "run_nonce": submission.run_nonce or "own", "pid": None, "mode": mode,
                    "started_at": owner["admitted_at"], "finished_at": None, "admission_hold": owner,
                }
                if resolved_priority == queue.OWNER_PRIORITY:
                    hold["priority"] = queue.OWNER_PRIORITY
                    hold["priority_reason"] = resolved_reason
                    if priority_inherited:
                        hold["priority_inherited"] = True
                store._write(store.record_path(task_id), hold, exclusive=True)
    except queue.Queued as queued:
        return queued
    return submission


def _capacity_refusal(*limits, reason=None, **extra):
    from lu_machinery.dispatcher import host_admission, store

    return host_admission.Refused(
        "❌ refused", 3, refusal_reason=reason or store.RefusalReason.HOST_CAPACITY,
        admission_record={"limits_hit": list(limits or ["load"]), **extra},
    )


def test_retry_stays_in_the_store_even_when_the_old_directory_is_reused(tmp_path, monkeypatch):
    """A recreated working directory must not become the retry's cwd or rebase explicit paths."""
    from types import SimpleNamespace

    from lu_machinery.dispatcher import cli

    host = _isolated_queue(tmp_path, monkeypatch)
    turn = tmp_path / "turn"
    turn.mkdir()
    (tmp_path / "cards" / "nested").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "cards" / "nested")
    with monkeypatch.context() as caller:
        caller.chdir(turn)
        _queue_submit("next", "--worktree=../tree", "--task-card", "../link/../card", refusal=_capacity_refusal())
    turn.rmdir()
    turn.mkdir()
    payload = json.loads(host.spawned[0].stdin.sent)
    monkeypatch.setattr(queue, "subprocess", SimpleNamespace(run=lambda cmd, **kw: (cmd, kw)))
    cmd, kwargs = queue._attempt(payload, b"work", "ticket")
    assert kwargs["cwd"] == host.tasks
    args = cli.build_parser().parse_args(cmd[cmd.index("dispatch"):])
    assert os.path.abspath(args.worktree) == str(tmp_path / "tree")
    assert Path(args.task_card).resolve() == tmp_path / "cards" / "card"


@pytest.mark.parametrize("source", [["--prompt-file", "brief"], ["--prompt-f=brief"]])
def test_retry_cannot_reclassify_a_private_prompt_as_public(source, private_repos, spec, monkeypatch):
    """Reading the brief from the queue pipe must not erase the file's private origin."""
    import dataclasses

    from lu_machinery.dispatcher import checks, cli

    private, _ = private_repos
    with monkeypatch.context() as caller:
        caller.chdir(private)
        Path("brief").write_bytes(spec.prompt_file.read_bytes())
        argv = queue._retry_argv(["dispatch", "--agent", "opencode", "--model", "test", *source])
    monkeypatch.chdir(spec.prompt_file.parent)
    args = cli.build_parser().parse_args(argv)
    retry = dataclasses.replace(spec, agent=args.agent, options={"prompt_file": args.prompt_file})
    with pytest.raises(ValueError, match="private prompt file"):
        checks.check_private_input(retry, "public")


def test_closed_peer_releases_a_shared_subscription_then_resumes_on_expiry(tmp_path, monkeypatch):
    """A pinned waiter can strand another server's subscription, or never wake up after maintenance."""
    import io

    from lu_machinery.dispatcher import placement, store

    waiting = _isolated_queue(tmp_path, monkeypatch)
    path = tmp_path / "closed-server.json"
    monkeypatch.setenv("LU_DISPATCH_CLOSED_SERVER_FILE", str(path))
    server = placement.Decision("peer", "explicit")
    pace = _capacity_refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
                             meter="codex:b", meter_defer="cadence")
    ticket = _queue_submit("pinned", "--server", "peer", refusal=pace, decision=server).ticket
    now = datetime.now(UTC)
    entry = {"server": "peer", "until": (now + timedelta(hours=1)).isoformat(), "reason": "restart"}
    path.write_text(json.dumps(entry))
    assert isinstance(_queue_submit("other", brief=b"other", meter="codex:b"), queue.Submission)

    ticks = []

    def advance(_ticket):
        ticks.append(True)
        assert len(ticks) <= 2
        if len(ticks) == 2:
            path.write_text(json.dumps({**entry, "until": now.isoformat()}))

    def try_dispatch(payload, brief, own):
        assert len(ticks) == 2
        monkeypatch.setenv(queue.TICKET_ENV, own)
        started = _queue_submit("pinned", "--server", "peer", brief=brief, decision=server, meter="codex:b")
        assert isinstance(started, queue.Submission)
        store.replace({**store.read("pinned"), "pid": os.getpid(), "status": "running"})
        return subprocess.CompletedProcess(payload["argv"], 0, stderr=b"")

    monkeypatch.setattr(queue, "_pause", advance)
    monkeypatch.setattr(queue, "_attempt", try_dispatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(waiting.spawned[0].stdin.sent.decode()))
    assert queue.main([ticket["file"], ticket["run_nonce"]]) == 0
    assert store.read("pinned")["run_nonce"] == ticket["run_nonce"] and not queue.tickets()


def test_owner_priority_goes_first_ahead_of_fourteen_waiting_starts(tmp_path, monkeypatch, capsys):
    """Defect class (machinery#3622 AC-01): an owner-priority order lands behind ordinary starts and reviews."""
    from lu_machinery.dispatcher import cli, placement, store

    _isolated_queue(tmp_path, monkeypatch)
    peer = placement.Decision("main", "full", {"main": 0.0}, {"peer": "load_above_aim"})
    for idx in range(12):
        _queue_submit(f"ord-{idx}", brief=f"ordinary-{idx}".encode(), refusal=_capacity_refusal("load"), decision=peer)
    for idx in range(2):
        _queue_submit(f"rev-{idx}", "--review-profile", "code", brief=f"review-{idx}".encode(),
                      mode="read-only", refusal=_capacity_refusal("load"), decision=peer)
    assert len(queue.tickets()) == 14

    owner = _queue_submit(
        "owner-1", "--priority", "owner", "--priority-reason", "owner waiting at screen",
        brief=b"owner-order-1", refusal=_capacity_refusal("load"), decision=peer, keeps_line=False,
    )
    assert isinstance(owner, queue.Queued)
    assert queue.view(owner.ticket)["position"] == 1
    assert queue.view(owner.ticket)["priority"] == "owner"
    assert queue.view(owner.ticket)["priority_reason"] == "owner waiting at screen"
    assert queue.tickets()[0]["task_id"] == "owner-1"
    assert owner.report() == 0
    assert "queued at position 1 (limit hit: load, priority: owner)" in capsys.readouterr().err

    # Every one of the 14 earlier starts is now behind owner-1; a second owner order is position 2, still ahead of reviews.
    assert queue.view(next(t for t in queue.tickets() if t["task_id"] == "rev-0"))["position"] == 2
    owner2 = _queue_submit(
        "owner-2", "--priority", "owner", "--priority-reason", "second order",
        brief=b"owner-order-2", refusal=_capacity_refusal("load"), decision=peer, keeps_line=False,
    )
    assert queue.view(owner2.ticket)["position"] == 2
    assert [t["task_id"] for t in queue.tickets()[:4]] == ["owner-1", "owner-2", "rev-0", "rev-1"]

    # When capacity frees, rev-0 cannot pass owner-1, while owner-1 starts immediately on either server.
    rev0 = next(t for t in queue.tickets() if t["task_id"] == "rev-0")
    monkeypatch.setenv(queue.TICKET_ENV, f"{rev0['file']}:{rev0['run_nonce']}")
    assert _queue_submit("rev-0", "--review-profile", "code", brief=b"review-0", mode="read-only").again
    monkeypatch.setenv(queue.TICKET_ENV, f"{owner.ticket['file']}:{owner.ticket['run_nonce']}")
    started = _queue_submit("owner-1", "--priority", "owner", "--priority-reason", "owner waiting at screen",
                            brief=b"owner-order-1", priority="owner", priority_reason="owner waiting at screen",
                            keeps_line=False)
    assert isinstance(started, queue.Submission)
    assert store.read("owner-1")["priority"] == "owner"

    # Submitting the same job at --priority owner while an ordinary copy is waiting refuses instead of duplicating.
    with pytest.raises(queue.Conflict, match="cancel ord-0 before starting the same job with --priority owner"):
        _queue_submit("ord-0-urgent", "--priority", "owner", "--priority-reason", "escalated",
                      brief=b"ordinary-0", priority="owner", priority_reason="escalated")

    # On a metered subscription, owner priority also goes ahead of waiting ordinary and review starts.
    queue.cancel("owner-2")
    pace_refusal = _capacity_refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
                                     meter="codex:b", meter_defer="cadence")
    _queue_submit("sub-ord", brief=b"sub-ord", refusal=pace_refusal)
    _queue_submit("sub-rev", "--review-profile", "code", brief=b"sub-rev", mode="read-only", refusal=pace_refusal)
    sub_owner = _queue_submit("sub-owner", "--priority", "owner", "--priority-reason", "fast lane",
                              brief=b"sub-owner", refusal=pace_refusal, priority="owner", priority_reason="fast lane",
                              keeps_line=False)
    assert queue.view(sub_owner.ticket)["position"] == 1
    assert queue._ahead_on_meter(sub_owner.ticket, "codex:b") == []
    assert cli._classify_dispatch_exception(queue.Conflict("priority_cap_reached: full")).code == "priority_cap_reached"


def test_owner_priority_is_inherited_by_reviews_and_helpers_without_consuming_cap(tmp_path, monkeypatch):
    """Defect class (machinery#3622 AC-02): a review or helper started by an owner task loses priority or hits the cap."""
    from lu_machinery.dispatcher import cli, ownership, store

    _isolated_queue(tmp_path, monkeypatch)
    # Four top-level owner tasks are already live/queued (at the cap of 4).
    running_parent = {
        "schema_version": 2, "task_id": "owner-parent", "run_nonce": "a" * 32, "status": "running",
        "agent": "codex", "mode": "workspace-write", "pid": os.getpid(),
        "process_start": worker._identity(os.getpid()), "started_at": store.now(),
        "priority": "owner", "priority_reason": "owner waiting at screen",
    }
    store._write(store.record_path("owner-parent"), running_parent, exclusive=True)
    for idx in range(2, 5):
        _queue_submit(f"owner-{idx}", "--priority", "owner", "--priority-reason", f"order {idx}",
                      brief=f"top-{idx}".encode(), refusal=_capacity_refusal("load"),
                      priority="owner", priority_reason=f"order {idx}")
    assert len(queue.active_owner_tasks()) == 4

    # An ordinary review waits behind the top-level queue.
    _queue_submit("ord-rev", "--review-profile", "code", brief=b"ord-rev", mode="read-only",
                  refusal=_capacity_refusal("load"))

    # Inside owner-parent, dispatching a review or helper inherits owner priority without --priority owner.
    monkeypatch.setenv(ownership.TASK_ID_ENV, "owner-parent")
    monkeypatch.setattr(ownership, "placed_parent", lambda _task: None)
    review_args = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only",
        "--review-profile", "code", "--task-id", "owner-rev", "--prompt", "review it",
    ])
    prio, reason, inherited = cli._resolve_priority(review_args, "owner-rev", None)
    assert (prio, reason, inherited) == ("owner", "owner waiting at screen", True)

    child_rev = _queue_submit(
        "owner-rev", "--review-profile", "code", brief=b"owner-rev", mode="read-only",
        refusal=_capacity_refusal("load"), priority=prio, priority_reason=reason, priority_inherited=inherited,
        keeps_line=False,
    )
    assert isinstance(child_rev, queue.Queued)
    shown = queue.view(child_rev.ticket)
    assert (shown["priority"], shown["priority_reason"], shown["priority_inherited"]) == (
        "owner", "owner waiting at screen", True)
    # Ahead of ord-rev, and does NOT add a 5th slot to active_owner_tasks.
    ids = [t["task_id"] for t in queue.tickets()]
    assert ids.index("owner-rev") < ids.index("ord-rev")
    assert len(queue.active_owner_tasks()) == 4

    # A settled owner parent grants nothing new, but the review it queued keeps its place.
    store._write(store.record_path("owner-parent"), {**running_parent, "status": "done", "finished_at": store.now()})
    assert cli._resolve_priority(review_args, "late-child", None) == (None, None, False)
    monkeypatch.setenv(queue.TICKET_ENV, f"{child_rev.ticket['file']}:{child_rev.ticket['run_nonce']}")
    retry = queue.Submission([])
    assert cli._resolve_priority(review_args, "owner-rev", retry) == (prio, reason, inherited)
    assert queue.view(retry.ticket)["priority"] == "owner"


def test_unauthorized_caller_and_fifth_owner_start_are_refused(tmp_path, monkeypatch):
    """Defect class (machinery#3622 AC-03): an unauthorized worker grants owner priority, or a fifth one slips past the cap."""
    from lu_machinery.dispatcher import cli, ownership, store

    _isolated_queue(tmp_path, monkeypatch)
    for var in (ownership.TASK_ID_ENV, "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC"):
        monkeypatch.delenv(var, raising=False)

    # Authorization matrix: only the CTO seat by default; dispatched workers and other seats refused.
    assert queue.owner_priority_allowed({"SESSION_SEAT": "cto"})
    assert queue.owner_priority_allowed({"SESSION_EPIC": "epics"})
    assert queue.owner_priority_allowed({}, "claude-cto")
    assert not queue.owner_priority_allowed({"SESSION_SEAT": "family"})
    assert not queue.owner_priority_allowed({}, "family")
    assert not queue.owner_priority_allowed({}, "codex-monitor")
    assert not queue.owner_priority_allowed({}, None)
    assert not queue.owner_priority_allowed({ownership.TASK_ID_ENV: "worker-1", "SESSION_SEAT": "cto"}, "claude-cto")
    assert not queue.owner_priority_allowed({"LU_WRITE_BOUNDARY_BROKER": "/tmp/b", "SESSION_SEAT": "cto"}, "claude-cto")

    # Adding a second seat in the single constant enables that non-worker seat while still refusing workers.
    monkeypatch.setattr(queue, "_EXTRA_OWNER_PRIORITY_SEATS", frozenset({"family"}))
    assert queue.owner_priority_allowed({"SESSION_SEAT": "family"})
    assert queue.owner_priority_allowed({}, "family")
    assert not queue.owner_priority_allowed({ownership.TASK_ID_ENV: "worker-1", "SESSION_SEAT": "family"}, "family")
    monkeypatch.setattr(queue, "_EXTRA_OWNER_PRIORITY_SEATS", frozenset())

    # _resolve_priority enforces authorization and reason requirements with clear sentences.
    parser = cli.build_parser()
    base = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--prompt", "x"]
    with pytest.raises(ValueError, match="--priority-reason requires --priority owner"):
        cli._resolve_priority(parser.parse_args([*base, "--priority-reason", "why"]), "t1", None)
    with pytest.raises(ValueError, match="--priority owner requires a non-empty --priority-reason"):
        cli._resolve_priority(parser.parse_args([*base, "--priority", "owner", "--priority-reason", "   "]), "t1", None)

    monkeypatch.setenv(ownership.TASK_ID_ENV, "worker-1")
    with pytest.raises(ValueError, match="priority_refused: only the CTO seat may set --priority owner"):
        cli._resolve_priority(
            parser.parse_args([*base, "--initiator", "claude-cto", "--priority", "owner", "--priority-reason", "rush"]),
            "t1", None,
        )
    monkeypatch.delenv(ownership.TASK_ID_ENV)
    monkeypatch.setenv("SESSION_SEAT", "cto")
    assert cli._resolve_priority(
        parser.parse_args([*base, "--priority", "owner", "--priority-reason", "person waiting"]), "t1", None,
    ) == ("owner", "person waiting", False)

    # Cap of 4: 2 running + 2 queued top-level owner tasks block a 5th on direct/no-queue paths and queue it otherwise.
    for idx in (1, 2):
        store._write(store.record_path(f"live-{idx}"), {
            "schema_version": 2, "task_id": f"live-{idx}", "run_nonce": f"{idx}" * 32, "status": "running",
            "agent": "codex", "mode": "workspace-write", "pid": os.getpid(),
            "process_start": worker._identity(os.getpid()), "started_at": store.now(),
            "priority": "owner", "priority_reason": "live order",
        }, exclusive=True)
    q3 = _queue_submit("q-3", "--priority", "owner", "--priority-reason", "queued 3", brief=b"q-3",
                       refusal=_capacity_refusal("load"), priority="owner", priority_reason="queued 3")
    _queue_submit("q-4", "--priority", "owner", "--priority-reason", "queued 4", brief=b"q-4",
                  refusal=_capacity_refusal("load"), priority="owner", priority_reason="queued 4")

    from lu_machinery.dispatcher import host_admission

    with pytest.raises(host_admission.Refused, match="priority_cap_reached: at most 4 --priority owner tasks"):
        queue.check_owner_cap()
    with pytest.raises(host_admission.Refused, match="priority_cap_reached"), queue.unclaimed("fifth-direct", owner_cap=True):
        pytest.fail("published fifth owner start")

    # Without --no-queue, a fifth owner order waits in the queue instead of hard-failing (both on capacity and publish),
    # without holding back other starts, and cancelling drops it cleanly.
    fifth_q = _queue_submit("fifth-q", "--priority", "owner", "--priority-reason", "fifth", brief=b"fifth-q",
                            refusal=_capacity_refusal("load"), priority="owner", priority_reason="fifth")
    assert isinstance(fifth_q, queue.Queued)
    assert fifth_q.ticket.get("waiting_owner_cap") is True and fifth_q.ticket["holds_back"] is False
    fifth_now = _queue_submit("fifth-now", "--priority", "owner", "--priority-reason", "fifth", brief=b"fifth-now",
                              priority="owner", priority_reason="fifth")
    assert isinstance(fifth_now, queue.Queued)
    assert fifth_now.ticket.get("waiting_owner_cap") is True and fifth_now.ticket["holds_back"] is False
    queue.cancel("fifth-q")
    queue.cancel("fifth-now")

    # A repeat of an already-queued owner job joins it; a retry of q-3 excludes itself and succeeds.
    repeat = _queue_submit("q-3-dup", "--priority", "owner", "--priority-reason", "same", brief=b"q-3",
                           refusal=_capacity_refusal("load"), priority="owner", priority_reason="same")
    assert isinstance(repeat, queue.Queued) and repeat.joined and repeat.ticket["task_id"] == "q-3"
    monkeypatch.setenv(queue.TICKET_ENV, f"{q3.ticket['file']}:{q3.ticket['run_nonce']}")
    assert isinstance(_queue_submit("q-3", "--priority", "owner", "--priority-reason", "queued 3", brief=b"q-3",
                                    priority="owner", priority_reason="queued 3"), queue.Submission)

    # Cancelling one frees a slot for a new 4th.
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    queue.cancel("q-4")
    assert isinstance(_queue_submit("new-4", "--priority", "owner", "--priority-reason", "fourth", brief=b"new-4",
                                    priority="owner", priority_reason="fourth"), queue.Submission)


def test_owner_priority_passes_the_even_line_while_hard_limits_still_refuse(tmp_path, monkeypatch, configured_roots):
    """A lead child skips the even line, a direct owner order waits for it, or priority bypasses hard limits."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery.dispatcher import cli, git, host_admission, ownership, providers, store
    from lu_machinery.orchestration import dispatch_admission as adm

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    for var in (ownership.TASK_ID_ENV, "LU_WRITE_BOUNDARY_BROKER", "LU_AGY_REVIEW_BROKER", "SESSION_SEAT",
                "SESSION_EPIC", "LU_FLEET_COMMS_RELAY", "LU_PLACED_WORKTREE", "LU_PLACED_LAUNCH"):
        monkeypatch.delenv(var, raising=False)

    start = datetime.now(UTC) - timedelta(hours=42)
    ahead_budget = {
        "generated_at": store.now(),
        "pools": {"codex:b": {
            "status": "cool", "used_pct": 40.0, "window_started_at": start.isoformat(),
            "weekly_resets_at": (start + timedelta(hours=168)).isoformat(), "target_reason": "reset",
        }},
    }
    conserve_budget = {
        "generated_at": store.now(),
        "pools": {"codex:b": {
            "status": "conserve", "conserve": True, "used_pct": 98.0, "window_started_at": start.isoformat(),
            "weekly_resets_at": (start + timedelta(hours=168)).isoformat(), "target_reason": "reset",
        }},
    }

    # A coordinator's new work keeps the line too, even if the coordinator itself has owner priority.
    seen_keeps_line: list[bool] = []
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setattr("lu_machinery.orchestration.coordinator_handoff.child_dispatch_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_turn_child_cap", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_k: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt", "b", "0" * 40))

    def capture_check(_mode, *, keeps_line=False, **_kwargs):
        seen_keeps_line.append(keeps_line)
        raise host_admission.Refused("stop", 3)

    monkeypatch.setattr(host_admission, "check", capture_check)
    monkeypatch.setattr(cli, "choose_account", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "plan_placement", lambda *_a, **_k: (None, (0, frozenset())))

    assert cli.main(["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--repo", "public",
                     "--task-id", "ord-line", "--prompt", "x", "--no-queue"]) == 3
    assert cli.main(["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--repo", "public",
                     "--task-id", "own-line", "--prompt", "x", "--no-queue",
                     "--priority", "owner", "--priority-reason", "owner waiting"]) == 3
    _write_live_owner_record("turn-lead", orchestrator={"stream": "epic:101"}, include_orchestrator=True)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "turn-lead")
    assert cli.main(["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--repo", "public",
                     "--task-id", "child-line", "--prompt", "x", "--no-queue"]) == 3
    assert seen_keeps_line == [True, False, True]

    # With keeps_line=True ordinary work hits ahead_of_line; with keeps_line=False owner work is admitted.
    ordinary_decision = adm.evaluate("workspace-write", tasks, placed=True, meter="codex:b",
                                     keeps_line=True, meter_budget=ahead_budget)
    assert not ordinary_decision.admitted and ordinary_decision.meter.defer == adm.MeterDefer.AHEAD_OF_LINE
    owner_decision = adm.evaluate("workspace-write", tasks, placed=True, meter="codex:b",
                                  keeps_line=False, meter_budget=ahead_budget)
    assert owner_decision.admitted

    # Hard limits (subscription allowance used up / conserve) still refuse owner-priority work.
    hard_limit = adm.evaluate("workspace-write", tasks, placed=True, meter="codex:b",
                              keeps_line=False, meter_budget=conserve_budget)
    assert not hard_limit.admitted and hard_limit.meter_refused


def test_placed_owner_parent_passes_priority_to_local_helper_via_scope_reply(tmp_path, monkeypatch):
    """A placed owner loses priority for a helper, or a placed coordinator gives its children the same privilege."""
    from lu_machinery.dispatcher import cli, ownership
    from lu_machinery.fleet_comms import peer_relay

    parent_record = {
        "task_id": "placed-owner", "repository": "agentic-machinery/machinery", "agent": "codex",
        "model": "gpt-6.2-sol", "resolved_model": "gpt-6.2-sol", "resolved_model_known": True,
        "run_nonce": "a" * 32, "mode": "workspace-write", "status": "running",
        "owned_paths": ["lu_machinery/dispatcher/queue.py"], "owned_path_grants": [],
        "worktree_base_sha": "0" * 40, "worktree_start_sha": "0" * 40,
        "worktree_base_ref": "origin/main", "worktree_remote_url": "https://github.com/agentic-machinery/machinery.git",
        "priority": "owner", "priority_reason": "owner waiting on peer",
    }
    reply = peer_relay._scope_reply(parent_record, unread_stop=False)
    assert set(reply["scope"]) == set(peer_relay.SCOPE_FIELDS)

    monkeypatch.setenv(ownership.TASK_ID_ENV, "placed-owner")
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    monkeypatch.setenv(peer_relay.RELAY_ENV, "main-relay")
    monkeypatch.delenv("LU_PLACED_LAUNCH", raising=False)
    monkeypatch.setattr(
        peer_relay, "_ssh",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, json.dumps(reply).encode(), b""),
    )

    helper_args = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only",
        "--task-id", "peer-helper", "--prompt", "check helper",
    ])
    assert cli._resolve_priority(helper_args, "peer-helper", None) == ("owner", "owner waiting on peer", True)

    # A placed coordinator's scope projection omits its orchestrator field. Its bound inbox still identifies it.
    with monkeypatch.context() as placed_turn:
        placed_turn.setenv("LU_INBOX_WORKER", f"placed-owner-{parent_record['run_nonce']}")
        assert cli._resolve_priority(helper_args, "peer-helper", None) == (None, None, False)

    # Older main reply without priority stays compatible and yields no inherited priority.
    legacy_reply = {k: v for k, v in reply.items() if k not in {"priority", "priority_reason"}}
    monkeypatch.setattr(
        peer_relay, "_ssh",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, json.dumps(legacy_reply).encode(), b""),
    )
    assert cli._resolve_priority(helper_args, "peer-helper", None) == (None, None, False)

    # Unexpected priority values in a scope reply fail closed.
    bad_reply = {**legacy_reply, "priority": "unexpected"}
    monkeypatch.setattr(
        peer_relay, "_ssh",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, json.dumps(bad_reply).encode(), b""),
    )
    with pytest.raises(ValueError, match="relay_scope_invalid"):
        peer_relay.task_scope("main-relay", "placed-owner", include_status=True)


def test_listing_reads_each_waiter_once_and_refreshes_after_cancellation(tmp_path, monkeypatch):
    """Re-reading the whole queue per position makes display quadratic in disk reads. Reusing reads across
    listings leaves a cancelled start ahead of its neighbours."""
    from lu_machinery.dispatcher import placement, store

    host = _isolated_queue(tmp_path, monkeypatch)
    for idx in range(5):
        _queue_submit(f"job-{idx}", brief=f"work-{idx}".encode(), refusal=_capacity_refusal("load"))
    first, paced, held, dead, last = queue.tickets()
    queue._save({**paced, "holds_back": False, "holds_turn": True, "meter": "codex:a"})
    queue._save({**dead, "process_start": None})
    queue._save({**last, "meter": "codex:a"})
    # A creation hold is still shown, but it no longer competes for capacity.
    store.record_path(held["task_id"]).write_text(json.dumps({"run_nonce": held["run_nonce"], "status": "spawning"}))
    expected = [queue.view(ticket) for ticket in queue.tickets()]
    loads, lookups, checks = [], [], []
    load, read, alive = placement._read_json, store.read, queue._alive
    with monkeypatch.context() as patch:
        patch.setattr(placement, "_read_json", lambda path: loads.append(path.name) or load(path))
        patch.setattr(store, "read", lambda name, **kw: lookups.append(name) or read(name, **kw))
        patch.setattr(queue, "_alive", lambda ticket: checks.append(ticket["task_id"]) or alive(ticket))
        shown = queue.rows(host.tasks)
    assert shown == expected
    assert shown[-1]["position"] == 3 and not shown[-2]["waiter_alive"]
    assert (len(loads), len(lookups), len(checks)) == (len(shown),) * 3

    queue.cancel(first["task_id"])
    refreshed = queue.rows(host.tasks)
    assert refreshed == [queue.view(ticket) for ticket in queue.tickets()]
    assert refreshed[-1]["position"] == 2


def _wait_with_ticks(monkeypatch, on_tick, *args, **kwargs):
    """``worker.wait`` on a clock that moves only when it sleeps; ``on_tick`` runs with the number of each sleep."""
    from types import SimpleNamespace

    clock = SimpleNamespace(now=0.0, ticks=0)

    def sleep(seconds):
        clock.now += seconds
        clock.ticks += 1
        on_tick(clock.ticks)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
        return (*worker.wait(*args, **kwargs), clock.ticks)


def test_a_wait_reads_only_its_own_ticket_each_tick_and_the_line_at_its_deadline(tmp_path, monkeypatch):
    """Defect class: each second of a wait on a queued start reads every ticket in the line, or the answer at the
    deadline shows the place that the start had when the wait began."""
    from lu_machinery.dispatcher import placement

    _isolated_queue(tmp_path, monkeypatch)
    for idx in range(4):
        _queue_submit(f"job-{idx}", brief=f"work-{idx}".encode(), refusal=_capacity_refusal("load"))
    own = next(ticket for ticket in queue.tickets() if ticket["task_id"] == "job-2")
    reads, per_tick, read_json = [], [], placement._read_json
    monkeypatch.setattr(placement, "_read_json", lambda path, *args: reads.append(path.name) or read_json(path, *args))

    def on_tick(number):
        per_tick.append(list(reads))
        if number == 2:
            queue.cancel("job-0")
        reads.clear()

    shown, code, ticks = _wait_with_ticks(monkeypatch, on_tick, "job-2", own["run_nonce"], timeout=4)
    assert (code, ticks, shown["status"], shown["position"]) == (124, 4, "queued", 2)
    assert per_tick[1:] == [[own["file"]]] * 3


@pytest.mark.parametrize(("change", "status", "code"), [
    ("cancelled", "cancelled", 1), ("process gone", "failed", 1), ("started", "done", 0), ("relaunched", "queued", 124),
])
def test_a_wait_sees_at_its_next_tick_that_its_start_no_longer_waits(tmp_path, monkeypatch, change, status, code):
    """Defect class: a wait that looks at one ticket only misses that its start was cancelled, lost its process, got a
    record or was submitted again under the same id, and goes on showing the old run."""
    from lu_machinery.dispatcher import store

    host = _isolated_queue(tmp_path, monkeypatch)
    _queue_submit("job", refusal=_capacity_refusal("load"))
    [ticket] = queue.tickets()

    def on_tick(number):
        if number != 2:
            return
        if change == "cancelled":
            queue.cancel("job")
        if change in ("process gone", "relaunched"):
            queue._save({**ticket, "process_start": "another process"})
        if change == "relaunched":  # another look settled the lost run, which frees its id
            assert queue.find("job") is None
            _queue_submit("job", refusal=_capacity_refusal("load"))
        if change == "started":  # the ticket is still there: its waiting process removes it a moment later
            store._write(host.tasks / "job.json", {
                "schema_version": 2, "task_id": "job", "run_nonce": ticket["run_nonce"], "status": "done", "pid": 1,
                "agent": "codex", "mode": "workspace-write"}, exclusive=True)

    shown, returned, ticks = _wait_with_ticks(monkeypatch, on_tick, "job", timeout=5)
    assert (shown["status"], returned, ticks) == (status, code, 5 if change == "relaunched" else 2)
    assert (shown["run_nonce"] != ticket["run_nonce"]) == (change == "relaunched")


def test_cadence_deferral_queues_once_joins_repeats_and_keeps_fifo_order(tmp_path, monkeypatch):
    """Defect class (#3325 AC-02/AC-03): a cadence-only deferral leaves a failed record instead of queueing once,
    duplicates on repeat, joins a different coordinator turn's ticket, or reorders waiting starts."""
    from lu_machinery.dispatcher import ownership, store
    from lu_machinery.orchestration import dispatch_admission as adm

    host = _isolated_queue(tmp_path, monkeypatch)
    cadence = _capacity_refusal(
        "subscription",
        reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        meter="agy:b",
        meter_defer="cadence",
        meter_effective_cap=3,
    )

    first = _queue_submit("agy-cadence-1", brief=b"same-read-only-job", mode="read-only", refusal=cadence)
    assert isinstance(first, queue.Queued) and not first.joined and not first.again
    assert first.ticket["limits"] == ["subscription_pace"]
    assert first.ticket["waits_for"] == ["subscription_pace"]
    assert first.ticket["holds_turn"] is True
    assert not (host.tasks / "agy-cadence-1.json").exists()

    # Repeating the exact job joins the single queued entry and creates no failure record.
    repeat = _queue_submit("agy-cadence-dup", brief=b"same-read-only-job", mode="read-only", refusal=cadence)
    assert isinstance(repeat, queue.Queued) and repeat.joined
    assert repeat.ticket["task_id"] == "agy-cadence-1"
    assert repeat.ticket["run_nonce"] == first.ticket["run_nonce"]
    assert len(queue.tickets()) == 1
    assert not list(host.tasks.glob("*.json"))

    # A coordinator turn's queued child is scoped to its own turn nonce so another turn never joins it.
    turn_a_nonce, turn_b_nonce = "a" * 32, "b" * 32
    monkeypatch.setenv(ownership.TASK_ID_ENV, "turn-coord")
    monkeypatch.setenv("LU_INBOX_WORKER", f"turn-coord-{turn_a_nonce}")
    turn_a = _queue_submit("turn-a-job", brief=b"shared-turn-brief", mode="read-only", refusal=cadence)
    assert isinstance(turn_a, queue.Queued) and not turn_a.joined
    assert turn_a.ticket.get("turn") == turn_a_nonce
    turn_a_dup = _queue_submit("turn-a-dup", brief=b"shared-turn-brief", mode="read-only", refusal=cadence)
    assert isinstance(turn_a_dup, queue.Queued) and turn_a_dup.joined and turn_a_dup.ticket["task_id"] == "turn-a-job"
    monkeypatch.setenv("LU_INBOX_WORKER", f"turn-coord-{turn_b_nonce}")
    turn_b = _queue_submit("turn-b-job", brief=b"shared-turn-brief", mode="read-only", refusal=cadence)
    assert isinstance(turn_b, queue.Queued) and not turn_b.joined and turn_b.ticket["task_id"] == "turn-b-job"
    assert turn_b.ticket.get("turn") == turn_b_nonce
    monkeypatch.delenv(ownership.TASK_ID_ENV)
    monkeypatch.delenv("LU_INBOX_WORKER")

    # A second distinct job queues behind the earlier entries; priority and FIFO order stay intact.
    second = _queue_submit("agy-cadence-2", brief=b"second-read-only-job", mode="read-only", refusal=cadence)
    assert isinstance(second, queue.Queued) and not second.joined
    assert [t["task_id"] for t in queue.tickets()] == ["agy-cadence-1", "turn-a-job", "turn-b-job", "agy-cadence-2"]

    # The waiter's own retry on cadence updates tries and raises again=True without writing any failed task record.
    monkeypatch.setenv(queue.TICKET_ENV, f"{first.ticket['file']}:{first.ticket['run_nonce']}")
    retry = _queue_submit("agy-cadence-1", brief=b"same-read-only-job", mode="read-only", refusal=cadence)
    assert isinstance(retry, queue.Queued) and retry.again
    assert queue.waiting("agy-cadence-1")["tries"] == 1
    assert not list(host.tasks.glob("*.json"))

    # Once cadence clears, the queued start runs once and leaves no failed record.
    monkeypatch.setenv(queue.TICKET_ENV, f"{first.ticket['file']}:{first.ticket['run_nonce']}")
    started = _queue_submit("agy-cadence-1", brief=b"same-read-only-job", mode="read-only")
    assert isinstance(started, queue.Submission)
    assert store.read("agy-cadence-1")["run_nonce"] == first.ticket["run_nonce"]
    assert not adm.is_admission_deferred(store.read("agy-cadence-1"))


def test_no_queue_cadence_records_deferred_while_controls_still_refuse_as_real_failures(tmp_path, monkeypatch):
    """Defect class (#3325 AC-03/AC-05): --no-queue cadence is counted as a failed task, or closed/used-up/cap=0/
    disk/release-hold controls either queue or get misclassified as deferred."""
    from lu_machinery.dispatcher import host_admission, store
    from lu_machinery.orchestration import dispatch_admission as adm

    host = _isolated_queue(tmp_path, monkeypatch)

    # Explicit --no-queue on cadence refuses at once (never queues) and records admission_class="deferred".
    cadence = _capacity_refusal(
        "subscription",
        reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        meter="codex:b",
        meter_defer="cadence",
        meter_effective_cap=2,
    )
    with pytest.raises(host_admission.Refused):
        _queue_submit("no-queue-cadence", "--no-queue", brief=b"opt-out", refusal=cadence)
    assert queue.tickets() == []
    deferred_records = [json.loads(p.read_text()) for p in host.tasks.glob("*.json")]
    assert len(deferred_records) == 1
    assert deferred_records[0]["status"] == "failed"
    assert deferred_records[0]["never_started_reason"] == "admission_capacity"
    assert deferred_records[0]["admission_class"] == adm.ADMISSION_CLASS_DEFERRED
    assert adm.is_admission_deferred(deferred_records[0]) is True

    # Controls (AC-03): closed/used-up account (conserve, rate_limited), cap=0, disk, and release_hold
    # MUST refuse immediately without queueing AND MUST NOT be tagged as deferred.
    controls = [
        ("ctrl-conserve", _capacity_refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
                                            meter="codex:b", meter_defer="conserve")),
        ("ctrl-ratelimited", _capacity_refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
                                               meter="codex:b", meter_defer="rate_limited")),
        ("ctrl-cap0", _capacity_refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
                                        meter="codex:b", meter_defer="cadence", meter_effective_cap=0)),
        ("ctrl-disk", _capacity_refusal("disk", reason=store.RefusalReason.DISK_PRESSURE, disk_refused=True)),
        ("ctrl-hold", _capacity_refusal("release_hold", "subscription",
                                        reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
                                        meter="codex:b", meter_defer="cadence")),
    ]
    for task_id, refusal in controls:
        with pytest.raises(host_admission.Refused):
            _queue_submit(task_id, brief=task_id.encode(), refusal=refusal)
    assert queue.tickets() == []
    by_requested = {
        rec.get("requested_task_id"): rec
        for rec in (json.loads(p.read_text()) for p in host.tasks.glob("*.json"))
    }
    for task_id, _ in controls:
        rec = by_requested[task_id]
        assert rec["status"] == "failed"
        assert "admission_class" not in rec
        assert adm.is_admission_deferred(rec) is False


def test_coordinator_turn_cannot_duplicate_an_already_prepared_job(tmp_path, monkeypatch):
    """Defect class (#3325 / PR #3940 F4): scoping queued ticket keys by coordinator turn nonce disables
    the start_already_prepared duplicate guard for orchestrator turns."""
    from lu_machinery.dispatcher import ownership, prepared_work

    _isolated_queue(tmp_path, monkeypatch)
    turn_nonce = "d" * 32
    monkeypatch.setenv(ownership.TASK_ID_ENV, "turn-coord")
    monkeypatch.setenv("LU_INBOX_WORKER", f"turn-coord-{turn_nonce}")

    # Compute the unscoped prepared-work key exactly as prepared_work.py does.
    from lu_machinery.dispatcher import cli, store

    brief = b"prepared-brief-for-turn-guard"
    args = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "workspace-write",
        "--task-id", "prep-1", "--prompt", brief.decode(),
    ])
    unscoped_key = queue.job_key(args, "codex", "public", store.digest(brief), account=None)
    monkeypatch.setattr(
        prepared_work, "list_prepared",
        lambda: [{"key": unscoped_key, "task_id": "prep-1", "current_task_id": "prep-1"}],
    )

    with pytest.raises(queue.Conflict, match="start_already_prepared"):
        _queue_submit("turn-dup-prep", brief=brief)


def _write_live_owner_record(task_id: str, *, mode: object = "workspace-write", orchestrator: object = None,
                             include_mode: bool = True, include_orchestrator: bool = False) -> dict:
    from lu_machinery.dispatcher import store

    record: dict = {
        "schema_version": 2, "task_id": task_id, "run_nonce": f"{abs(hash(task_id)):032x}"[:32],
        "status": "running", "agent": "codex", "pid": os.getpid(),
        "process_start": worker._identity(os.getpid()), "started_at": store.now(),
        "priority": queue.OWNER_PRIORITY, "priority_reason": "owner active",
    }
    if include_mode:
        record["mode"] = mode
    if include_orchestrator:
        record["orchestrator"] = orchestrator
    store._write(store.record_path(task_id), record, exclusive=True)
    return record


@pytest.mark.parametrize("review", [False, True])
def test_lead_work_cannot_keep_inherited_priority_ahead_of_an_owner_order_on_retry(tmp_path, monkeypatch, review):
    """A queued lead child or a legacy child's review jumps ahead of the next direct owner order."""
    from lu_machinery.dispatcher import cli, ownership, store

    _isolated_queue(tmp_path, monkeypatch)
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    lead = _write_live_owner_record("turn-lead", orchestrator={"stream": "epic:101"}, include_orchestrator=True)
    parent = lead
    flags = []
    if review:
        # A writer launched before the change still has the lead's label. Its review has no turn of its own.
        parent = _write_live_owner_record("legacy-writer")
        parent.update(priority_inherited=True, parent_task_id=lead["task_id"],
                      parent_run_nonce=lead["run_nonce"], parent_stream="epic:101")
        store._write(store.record_path(parent["task_id"]), parent)
        flags = ["--review-profile", "code"]
    with monkeypatch.context() as caller:
        caller.setenv(ownership.TASK_ID_ENV, parent["task_id"])
        if not review:
            caller.setenv("LU_INBOX_WORKER", f"turn-lead-{lead['run_nonce']}")
        old = _queue_submit("queued-child", *flags, mode="read-only", brief=b"child", refusal=_capacity_refusal(),
                            priority="owner", priority_reason="lead", priority_inherited=True, keeps_line=False).ticket
        if not review:
            queue._save({**old, "parent_stream": "epic:101"})
    # The direct order arrives after the stale ticket. It gets the first place before the child's next attempt.
    direct = _queue_submit("owner", "--priority", "owner", "--priority-reason", "direct",
                           brief=b"direct", refusal=_capacity_refusal())
    assert queue.view(direct.ticket)["position"] == 1
    assert queue.active_owner_tasks() == ["owner"]
    child = queue.waiting("queued-child")
    assert queue.view(child)["priority"] == ("review" if review else "ordinary")
    assert queue.view(child)["position"] == 2
    assert child["keeps_line"] is not review
    monkeypatch.setenv(ownership.TASK_ID_ENV, parent["task_id"])
    args = cli.build_parser().parse_args(["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol",
                                          "--mode", "read-only", "--prompt", "child", *flags])
    assert cli._resolve_priority(args, "new-child", None) == (None, None, False)
    store._write(store.record_path(parent["task_id"]), {**parent, "status": "done", "finished_at": store.now()})
    monkeypatch.setenv(queue.TICKET_ENV, f"{old['file']}:{old['run_nonce']}")
    retry = queue.Submission([])
    assert cli._resolve_priority(args, "queued-child", retry) == (None, None, False)
    retry.bind(args, "codex", "public", "queued-child", b"child")
    assert all(retry.request[k] == old[k] for k in ("file", "task_id", "run_nonce", "queued_at"))


def test_monitor_distinguishes_owner_places_from_queue_order(tmp_path, monkeypatch, configured_roots):
    """The two Monitor lists give an owner wait the same reason as an ordinary start behind another."""
    from lu_machinery.api import delegate_router, fleet_workers_collect, monitor_context
    from lu_machinery.dispatcher import store

    host = _isolated_queue(tmp_path, monkeypatch)
    monkeypatch.setattr(delegate_router.config, "BATCH_STATE_DIR", host.tasks.parent)
    holders = [f"owner-{index}" for index in range(1, 5)]
    for task_id in holders:
        _write_live_owner_record(task_id)
    _write_live_owner_record("coordinator", orchestrator={"stream": "epic:100"}, include_orchestrator=True)
    owner = _queue_submit("owner-5", brief=b"owner 5", priority="owner", priority_reason="urgent",
                          refusal=_capacity_refusal("load"))
    assert isinstance(owner, queue.Queued)
    before = "2026-12-29T15:21:00Z"
    since = "2026-12-29T15:22:00Z"
    # Simulate a ticket whose previous try stopped behind an older order, before all four places filled.
    queue._save({**owner.ticket, "queued_at": before, "limits_since": before, "waiting_owner_cap": False})
    with monkeypatch.context() as retry:
        retry.setenv(queue.TICKET_ENV, f"{owner.ticket['file']}:{owner.ticket['run_nonce']}")
        retry.setattr(store, "now", lambda: since)
        retried = _queue_submit("owner-5", brief=b"owner 5", priority="owner", priority_reason="urgent")
        assert isinstance(retried, queue.Queued) and retried.again
    _queue_submit("first", brief=b"first", refusal=_capacity_refusal("load"))
    later = _queue_submit("later", brief=b"later")
    assert isinstance(later, queue.Queued) and later.ticket["limits"] == ["queue_order"]

    for rows in (delegate_router._panel_queue(None), fleet_workers_collect.running_work(monitor_context.fixture_context(tmp_path).with_roots(batch_state_dir=host.tasks.parent))["items"]):
        by_id = {row["task_id"]: row for row in rows}
        assert by_id["owner-5"]["owner_place"] == {"holders": holders, "since": since}
        assert "owner_place" not in by_id["later"]
        assert by_id["later"]["limits"] == ["queue_order"]


def test_orchestrator_turns_do_not_consume_or_hit_owner_cap_while_stream_lease_still_refuses(
    tmp_path, monkeypatch, configured_roots,
):
    """Defect class (#3325 / #3170 AC-01/AC-04): live coordinator turns consume the four owner-order places and
    block a fifth lead, or exempting leads weakens same-stream lease exclusion."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from lu_machinery.dispatcher import cli, environment, git, host_admission, ownership, providers, store
    from lu_machinery.orchestration import dispatch_isolation

    _isolated_queue(tmp_path, monkeypatch)
    for var in (ownership.TASK_ID_ENV, "LU_WRITE_BOUNDARY_BROKER", "LU_AGY_REVIEW_BROKER", "SESSION_SEAT",
                "SESSION_EPIC", "LU_FLEET_COMMS_RELAY", "LU_PLACED_WORKTREE", "LU_PLACED_LAUNCH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")

    # Four owner orders and four coordinator leads are live at once.
    for idx in range(1, 5):
        _write_live_owner_record(f"ord-{idx}")
        _write_live_owner_record(f"turn-lead-{idx}", orchestrator={"stream": f"epic:{100 + idx}"},
                                 include_orchestrator=True)

    assert queue.active_owner_tasks() == ["ord-1", "ord-2", "ord-3", "ord-4"]

    # A fifth coordinator lead starts through cli.main with --priority owner (not refused by check_owner_cap).
    monkeypatch.setattr(cli, "_parent_linkage", lambda *_a: {})
    monkeypatch.setattr(cli, "choose_account", lambda *_a, **_k: None)
    monkeypatch.setattr(environment, "orchestrator_identity",
                        lambda stream, **_k: SimpleNamespace(slot=f"lead-{stream}", session_epic=stream))
    monkeypatch.setattr(host_admission, "check_turn_child_cap", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "plan_placement", lambda *_a, **_k: (None, (0, frozenset())))
    monkeypatch.setattr(host_admission, "check", lambda *_a, **_k: SimpleNamespace(
        admitted=True, meter=None, thresholds=None, limits_hit=[]))
    monkeypatch.setattr(providers, "workspace_sources_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt", "codex/turn-lead-5", "0" * 40))
    monkeypatch.setattr(dispatch_isolation, "probe_isolation", lambda: SimpleNamespace(ready=True, reason=None))

    reserved_turns: list[dict] = []
    claimed_streams = {"epic:101", "epic:102", "epic:103", "epic:104"}

    @contextmanager
    def fake_reserve(task_id, mode, _decision, *, orchestrator=None, priority_fields=None, gate=None, **_kwargs):
        stream = (orchestrator or {}).get("stream")
        if stream in claimed_streams:
            raise host_admission.Refused(
                f"❌ orchestrator_stream_leased: {stream} has an active lease",
                3,
                refusal_reason=store.RefusalReason.TURN_STREAM_LEASED,
            )
        with gate or contextlib.nullcontext():
            claimed_streams.add(stream)
            reserved_turns.append({"task_id": task_id, "orchestrator": orchestrator, "priority_fields": priority_fields})
        raise host_admission.Refused("reserved_ok_stop", 0)

    import contextlib

    monkeypatch.setattr(host_admission, "reserve", fake_reserve)

    fifth_lead_argv = [
        "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "orchestrator",
        "--stream", "epic:105", "--initiator", "claude-cto", "--repo", "public",
        "--task-id", "turn-lead-5", "--prompt", "lead fifth stream",
        "--priority", "owner", "--priority-reason", "lead startup",
    ]
    assert cli.main(fifth_lead_argv) == 0
    assert len(reserved_turns) == 1
    assert reserved_turns[0]["task_id"] == "turn-lead-5"
    assert reserved_turns[0]["orchestrator"] == {"stream": "epic:105"}
    assert reserved_turns[0]["priority_fields"] == {"priority": "owner", "priority_reason": "lead startup"}

    # A second turn on the already-leased stream epic:105 is still refused by its stream lease.
    dup_refusals: list[cli.DispatchRefusal] = []
    dup_lead_argv = [
        "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "orchestrator",
        "--stream", "epic:105", "--initiator", "claude-cto", "--repo", "public",
        "--task-id", "turn-lead-5b", "--prompt", "duplicate stream turn",
        "--priority", "owner", "--priority-reason", "lead startup",
    ]
    assert cli.main(dup_lead_argv, refusal_out=dup_refusals) == 3
    assert dup_refusals == [cli.DispatchRefusal("turn_stream_leased")]


def test_fifth_owner_order_waits_once_joins_repeats_and_starts_when_a_place_frees(tmp_path, monkeypatch):
    """Defect class (#3325 / #3170 AC-02/AC-03/AC-04): a fifth owner order is dropped with a hard error instead of
    waiting once in the queue, blocks ordinary starts while waiting, or loses FIFO when a place opens."""
    from lu_machinery.dispatcher import store

    host = _isolated_queue(tmp_path, monkeypatch)
    orders = [_write_live_owner_record(f"ord-{idx}") for idx in range(1, 5)]
    for idx in range(1, 5):
        _write_live_owner_record(f"turn-lead-{idx}", orchestrator={"stream": f"epic:{200 + idx}"},
                                 include_orchestrator=True)

    # Fifth order joins the queue once and leaves no failed record.
    fifth = _queue_submit(
        "ord-5", "--priority", "owner", "--priority-reason", "fifth urgent order",
        brief=b"order-5-brief", priority="owner", priority_reason="fifth urgent order",
    )
    assert isinstance(fifth, queue.Queued) and not fifth.joined and not fifth.again
    assert fifth.ticket["limits"] == ["queue_order"]
    assert fifth.ticket["waiting_owner_cap"] is True
    assert fifth.ticket["holds_back"] is False
    assert fifth.ticket["holds_turn"] is False
    assert not (host.tasks / "ord-5.json").exists()

    # Repeating the exact same fifth order joins the single queued ticket without creating a second one or a failure.
    repeat = _queue_submit(
        "ord-5-retry", "--priority", "owner", "--priority-reason", "fifth urgent order",
        brief=b"order-5-brief", priority="owner", priority_reason="fifth urgent order",
    )
    assert isinstance(repeat, queue.Queued) and repeat.joined
    assert repeat.ticket["task_id"] == "ord-5"
    assert repeat.ticket["run_nonce"] == fifth.ticket["run_nonce"]
    assert len(queue.tickets()) == 1

    # Waiting on the owner cap must NOT hold back an ordinary start on free host capacity.
    ordinary = _queue_submit("ordinary-1", brief=b"ordinary-work")
    assert isinstance(ordinary, queue.Submission)
    assert store.read("ordinary-1")["status"] == "spawning"

    # While all four orders are live, active_owner_tasks still lists only the four holding places,
    # _still_waiting stays True, and a sixth order waits behind the fifth.
    assert queue.active_owner_tasks() == ["ord-1", "ord-2", "ord-3", "ord-4"]
    assert queue._still_waiting(fifth.ticket, account_pinned=False) is True
    sixth = _queue_submit(
        "ord-6", "--priority", "owner", "--priority-reason", "sixth urgent order",
        brief=b"order-6-brief", priority="owner", priority_reason="sixth urgent order",
    )
    assert isinstance(sixth, queue.Queued) and not sixth.joined
    assert queue.active_owner_tasks() == ["ord-1", "ord-2", "ord-3", "ord-4"]

    # When one of the four live orders finishes, the sixth cannot jump ahead of the fifth,
    # while the fifth wakes up and starts.
    store._write(store.record_path("ord-1"), {**orders[0], "status": "done", "finished_at": store.now()})
    assert queue._still_waiting(fifth.ticket, account_pinned=False) is False
    assert queue._still_waiting(sixth.ticket, account_pinned=False) is True

    monkeypatch.setenv(queue.TICKET_ENV, f"{sixth.ticket['file']}:{sixth.ticket['run_nonce']}")
    sixth_retry = _queue_submit(
        "ord-6", "--priority", "owner", "--priority-reason", "sixth urgent order",
        brief=b"order-6-brief", priority="owner", priority_reason="sixth urgent order",
    )
    assert isinstance(sixth_retry, queue.Queued) and sixth_retry.again

    monkeypatch.setenv(queue.TICKET_ENV, f"{fifth.ticket['file']}:{fifth.ticket['run_nonce']}")
    started = _queue_submit(
        "ord-5", "--priority", "owner", "--priority-reason", "fifth urgent order",
        brief=b"order-5-brief", priority="owner", priority_reason="fifth urgent order",
    )
    assert isinstance(started, queue.Submission)
    assert store.read("ord-5")["priority"] == "owner"


def test_unqueued_fifth_owner_order_refusal_names_the_four_and_uses_deferred_class(
    tmp_path, monkeypatch, configured_roots, capsys,
):
    """Defect class (#3325 / #3170 AC-02/AC-03): an unqueued fifth owner order names leads instead of the four
    counting orders, exits as a non-retryable failure, or omits the deferred admission class (#3940)."""
    from lu_machinery.dispatcher import cli, ownership
    from lu_machinery.orchestration import dispatch_admission as adm
    from lu_machinery.tools import failure_causes

    host = _isolated_queue(tmp_path, monkeypatch)
    for var in (ownership.TASK_ID_ENV, "LU_WRITE_BOUNDARY_BROKER", "LU_AGY_REVIEW_BROKER", "SESSION_SEAT",
                "SESSION_EPIC", "LU_FLEET_COMMS_RELAY", "LU_PLACED_WORKTREE", "LU_PLACED_LAUNCH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setattr(cli, "choose_account", lambda *_a, **_k: None)

    for idx in range(1, 5):
        _write_live_owner_record(f"ord-{idx}")
        _write_live_owner_record(f"turn-lead-{idx}", orchestrator={"stream": f"epic:{300 + idx}"},
                                 include_orchestrator=True)

    refusals: list[cli.DispatchRefusal] = []
    rc = cli.main(
        [
            "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only",
            "--repo", "public", "--task-id", "ord-5-nq", "--prompt", "fifth order no queue",
            "--no-queue", "--priority", "owner", "--priority-reason", "urgent order",
        ],
        refusal_out=refusals,
    )
    stderr = capsys.readouterr().err
    assert rc == 3
    assert refusals == [cli.DispatchRefusal("priority_cap_reached")]
    assert "priority_cap_reached" in stderr
    assert "(active: ord-1, ord-2, ord-3, ord-4)" in stderr
    assert "turn-lead-" not in stderr
    assert queue.tickets() == []

    refusal_records = [
        json.loads(p.read_text()) for p in host.tasks.glob("*.json")
        if json.loads(p.read_text()).get("requested_task_id") == "ord-5-nq"
    ]
    assert len(refusal_records) == 1
    rec = refusal_records[0]
    assert rec["status"] == "failed"
    assert rec["never_started_reason"] == "admission_capacity"
    assert rec["refusal_reason"] == "host_capacity"
    assert rec["admission_class"] == adm.ADMISSION_CLASS_DEFERRED
    assert adm.is_admission_deferred(rec) is True
    assert failure_causes.classify_failure_cause(rec) == (None, None)


@pytest.mark.parametrize(("label", "kwargs"), [
    ("missing_mode_with_orchestrator", {"include_mode": False, "include_orchestrator": True,
                                        "orchestrator": {"stream": "epic:901"}}),
    ("none_mode_with_orchestrator", {"mode": None, "include_orchestrator": True,
                                     "orchestrator": {"stream": "epic:902"}}),
    ("empty_mode", {"mode": "", "include_orchestrator": True, "orchestrator": {"stream": "epic:903"}}),
    ("non_string_mode", {"mode": 42, "include_orchestrator": True, "orchestrator": {"stream": "epic:904"}}),
    ("malformed_orchestrator_stream", {"mode": "workspace-write", "include_orchestrator": True,
                                       "orchestrator": {"stream": "not-an-epic"}}),
    ("non_dict_orchestrator", {"mode": "workspace-write", "include_orchestrator": True,
                               "orchestrator": "epic:905"}),
    ("read_only_with_orchestrator", {"mode": "read-only", "include_orchestrator": True,
                                     "orchestrator": {"stream": "epic:906"}}),
])
def test_unreadable_mode_counts_as_an_owner_order(tmp_path, monkeypatch, label, kwargs):
    """Defect class (#3325 / #3170 AC-04): an active owner record with an unreadable or inconsistent mode is
    treated as an exempt coordinator turn instead of failing closed as an order."""
    from lu_machinery.dispatcher import host_admission

    _isolated_queue(tmp_path, monkeypatch)
    for idx in range(1, 4):
        _write_live_owner_record(f"ord-{idx}")
    for idx in range(1, 5):
        _write_live_owner_record(f"turn-lead-{idx}", orchestrator={"stream": f"epic:{400 + idx}"},
                                 include_orchestrator=True)
    _write_live_owner_record(f"bad-{label}", **kwargs)

    active = queue.active_owner_tasks()
    assert active == sorted([f"bad-{label}", "ord-1", "ord-2", "ord-3"])
    with pytest.raises(host_admission.Refused, match=f"bad-{label}"):
        queue.check_owner_cap()


def test_a_wait_survives_concurrent_record_creation_and_unused_hold_removal(tmp_path, monkeypatch):
    """Defect class (#3593): dispatch wait fails with TASK_RECORD_UNREADABLE when a queued start creates its task
    record between os.stat and _proven_absent's os.lstat in store._locate_record, or when an unused admission hold
    is removed between _locate_record and _read_path in store.read; a real dangling symlink must still refuse."""
    from pathlib import Path

    from lu_machinery.dispatcher import store

    host = _isolated_queue(tmp_path, monkeypatch)

    # 1. Record created between os.stat (FileNotFoundError) and _proven_absent's os.lstat while wait polls the ticket.
    _queue_submit("race-create", refusal=_capacity_refusal("load"))
    [ticket] = queue.tickets()
    record_path = host.tasks / "race-create.json"
    real_stat = os.stat
    create_armed = False
    create_fired = False

    def stat_then_create(path, *args, **kwargs):
        nonlocal create_fired
        try:
            return real_stat(path, *args, **kwargs)
        except FileNotFoundError:
            if create_armed and not create_fired and Path(path) == record_path:
                create_fired = True
                store._write(record_path, {
                    "schema_version": 2, "task_id": "race-create", "run_nonce": ticket["run_nonce"],
                    "status": "done", "pid": 1, "agent": "codex", "mode": "workspace-write",
                }, exclusive=True)
            raise

    def on_create_tick(number):
        nonlocal create_armed
        if number == 1:
            create_armed = True

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", stat_then_create)
        shown, code, ticks = _wait_with_ticks(monkeypatch, on_create_tick, "race-create", ticket["run_nonce"], timeout=5)
    assert create_fired
    assert (shown["status"], shown["run_nonce"], code, ticks) == ("done", ticket["run_nonce"], 0, 1)

    # 2. Unused admission hold unlinked between _locate_record and _read_path while wait polls the ticket.
    _queue_submit("race-unlink", brief=b"second", refusal=_capacity_refusal("load"))
    hold_ticket = next(item for item in queue.tickets() if item["task_id"] == "race-unlink")
    hold_path = host.tasks / "race-unlink.json"
    store._write(hold_path, {
        "schema_version": 2, "task_id": "race-unlink", "run_nonce": hold_ticket["run_nonce"],
        "status": "spawning", "pid": None, "agent": "codex", "mode": "workspace-write",
        "admission_hold": {"run_nonce": hold_ticket["run_nonce"], "admitted_at": store.now()},
    }, exclusive=True)
    real_read_text = store._read_record_text
    unlink_fired = False

    def unlink_before_open(path):
        nonlocal unlink_fired
        if not unlink_fired and Path(path) == hold_path:
            unlink_fired = True
            hold_path.unlink()
        return real_read_text(path)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_read_record_text", unlink_before_open)
        shown, code, _ticks = _wait_with_ticks(
            monkeypatch, lambda _n: None, "race-unlink", hold_ticket["run_nonce"], timeout=2,
        )
    assert unlink_fired
    assert (shown["status"], shown["run_nonce"], code) == ("queued", hold_ticket["run_nonce"], 124)

    # 3. Control: a real dangling symlink at the record path still fails closed as TASK_RECORD_UNREADABLE.
    dangling = host.tasks / "dangling-task.json"
    dangling.symlink_to(tmp_path / "missing-target.json")
    with pytest.raises(store.TaskRecordError, match="TASK_RECORD_UNREADABLE"):
        store.read("dangling-task", missing_ok=True)


def test_waiter_checks_one_live_predecessor_and_passes_dead_and_cancelled_starts(tmp_path, monkeypatch):
    """A waiter reads the entire queue every tick or stays behind a cancelled or dead owner."""
    from pathlib import Path

    _isolated_queue(tmp_path, monkeypatch)
    first, second = [
        _queue_submit(name, "--server", "main", brief=name.encode(), refusal=_capacity_refusal()).ticket
        for name in ("first", "second")
    ]
    owner = _queue_submit("urgent", "--server", "main", brief=b"owner", priority="owner",
                          priority_reason="urgent", refusal=_capacity_refusal()).ticket
    later = _queue_submit("later", "--server", "main", brief=b"later", refusal=_capacity_refusal()).ticket
    # Give the directory a known order. Reading beyond a live blocker would also open unrelated tickets.
    paths = [queue.directory() / t["file"] for t in (later, owner, first, second)]
    opened = []
    read = queue._load

    def observe(path, run_nonce=None):
        opened.append(path)
        return read(path, run_nonce)

    monkeypatch.setattr(queue, "_main_full", lambda _: False)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "glob", lambda path, pattern: iter(paths))
        patch.setattr(queue, "_load", observe)
        assert queue._still_waiting(first, account_pinned=False)
        assert paths[-1] not in opened
    assert not queue._still_waiting(owner, account_pinned=False)
    assert queue.cancel("urgent")["status"] == "cancelled"
    assert not queue._still_waiting(first, account_pinned=False)
    assert queue._still_waiting(second, account_pinned=False)
    queue._save({**first, "process_start": None})
    assert not queue._still_waiting(second, account_pinned=False)
    assert queue._still_waiting(later, account_pinned=False)


@pytest.mark.parametrize("release", ["room", "unknown"])
def test_busy_scaled_writer_samples_pressure_without_restarting_dispatch(write_scaler, monkeypatch, release, configured_roots):
    """A busy main starts a dispatcher every tick, loses the pressure sample or misses a free slot."""
    from lu_machinery.dispatcher import store

    # Use the scaler's real task store and its admission lock.
    write_scaler.occupy(1)
    assert write_scaler.at(0)["max_live_write_workers"] == 2
    write_scaler.occupy(0)
    write_scaler.inputs.load = 2
    ticket = dict(task_id="busy", file="busy.json", run_nonce="a", server="main", mode="workspace-write",
                  agent="codex", model=None, write=True, waits_for=["load"], holds_back=True,
                  unfit={}, queued_at=store.now(), tries=1, cancelling=False)
    queue._save(ticket)
    ticks = []

    def wake(seconds):
        ticks.append(seconds)
        assert 0 < seconds <= 60 and len(ticks) <= 2
        if len(ticks) == 2:
            assert json.loads(write_scaler.state.read_text())["limit"] == 1
            write_scaler.inputs.load = 0 if release == "room" else None

    def attempt(*args):
        assert len(ticks) == 2
        (queue.directory() / ticket["file"]).unlink()
        return subprocess.CompletedProcess([], 0, b"", b"")

    import io

    monkeypatch.setattr("sys.stdin", io.StringIO('{"brief": ""}'))
    monkeypatch.setattr(queue.time, "sleep", wake)
    monkeypatch.setattr(queue, "_attempt", attempt)
    assert queue.main([ticket["file"], ticket["run_nonce"]]) == 0
    assert len(ticks) == 2


@pytest.mark.parametrize("review", [False, True])
def test_waiter_rechecks_only_its_turn_slots_and_retries_when_unknown_or_free(tmp_path, monkeypatch, review):
    """A full child cap causes repeated dispatches, or an expired observation strands a child."""
    from lu_machinery.dispatcher import cli, store
    from lu_machinery.orchestration import dispatch_admission as admission

    _isolated_queue(tmp_path, monkeypatch)
    reason = store.RefusalReason.TURN_REVIEW_CHILD_CAP if review else store.RefusalReason.TURN_CHILD_CAP
    job = _queue_submit("child", "--server", "peer", refusal=_capacity_refusal()).ticket
    job.update(turn="parent-run", limits=[str(reason)], refusal_reason=str(reason), review=review,
               mode="read-only" if review else "workspace-write", waits_for=[], holds_back=False)
    parent = dict(parent_task_id="turn", parent_run_nonce="parent-run", parent_stream="epic:1")
    monkeypatch.setattr(cli, "_parent_linkage", lambda *_: parent)
    children = {(False, "parent-run"): 0, (True, "parent-run"): 0}
    children[review, "parent-run"] = 100

    def count(root, parent_id, nonce, *, review):
        assert root == queue.tasks_dir() and parent_id == "turn"
        if not children:
            raise OSError("inventory unavailable")
        return children[review, nonce]

    monkeypatch.setattr(admission, "count_turn_children", count)
    assert queue._still_waiting(job, account_pinned=False)
    children[review, "parent-run"] = 0
    assert not queue._still_waiting(job, account_pinned=False)
    children.clear()
    assert not queue._still_waiting(job, account_pinned=False)


def test_pinned_line_renews_a_mixed_wait_without_hiding_an_open_or_unknown_account(tmp_path, monkeypatch):
    """A later opening or a simultaneous peer limit restarts dispatch for a still-closed line."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery.dispatcher import pool_selector
    from lu_machinery.orchestration import dispatch_admission as admission

    _isolated_queue(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    row = {"status": "cool", "used_pct": 40.0, "window_started_at": (now - timedelta(hours=42)).isoformat(),
           "weekly_resets_at": (now + timedelta(hours=126)).isoformat(), "target_reason": "reset"}
    budget = {"generated_at": now.isoformat(), "pools": {"codex:b": row}}
    line = admission._meter_line("codex:b", budget, now)
    assert line["starts_at"]
    _queue_submit("first", "--server", "peer", brief=b"other", refusal=_capacity_refusal())
    refusal = _capacity_refusal("subscription", meter="codex:b", meter_defer="ahead_of_line", meter_line=line)
    job = _queue_submit("line", "--server", "peer", refusal=refusal).ticket
    # A later placement attempt found the peer full before it reached the subscription check.
    job.update(limits=["load_above_aim"], waits_for=["load_above_aim", "subscription_pace"], holds_turn=False)
    queue._save(job)
    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    row["used_pct"] = 45.0
    assert queue._still_waiting(job, account_pinned=True)
    updated = queue._held(job)
    assert updated["line"]["starts_at"] == admission._meter_line("codex:b", budget, now)["starts_at"]
    assert updated["tries"] == 0 and not updated["holds_turn"]
    assert not queue._still_waiting(updated, account_pinned=False)
    row["used_pct"] = 5.0
    assert not queue._still_waiting(updated, account_pinned=True)
    row["used_pct"] = 45.0
    budget["generated_at"] = (now - timedelta(hours=1)).isoformat()
    assert not queue._still_waiting(updated, account_pinned=True)


def _busy_peer(monkeypatch):
    from lu_machinery.dispatcher import hands_ssh, placement

    name = "codex:workspace-write"
    peer = placement.ServerEntry("", "", "", "", "normal", 0, (name,), 0)
    fleet = placement.PlacementConfiguration(placement.PlacementSettings(enabled=True), protocol_version=1,
                                             wheel_sha256="b" * 64, classes={name: placement.ClassReserve(name, 1)},
                                             servers={"peer": peer})
    reply = dict(ok=True, server="peer", protocol_version=1, wheel_sha256=fleet.wheel_sha256,
                 boot_id="12345678-1234-1234-1234-123456789abc", available_memory_bytes=128 * 1024**3,
                 available_cpu=4, ops_slice_memory_bytes=0, runner_slice_memory_bytes=0, sources_available=True,
                 memory_psi_some_avg10=0, memory_psi_some_avg60=0, memory_psi_some_avg300=0,
                 memory_psi_some_total=0, memory_psi_age_s=0, load_per_cpu=10.0)
    probes = []
    hands = hands_ssh.SshHands.__new__(hands_ssh.SshHands)
    hands.server = "peer"
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: fleet)
    monkeypatch.setattr(placement.PlacementConfiguration, "hands", lambda _, server: hands)
    monkeypatch.setattr(hands, "_call", lambda verb: (probes.append(verb) or reply, b""))
    return reply, probes


def test_pinned_peer_load_wakes_on_room_or_unknown_and_only_the_head_probes(tmp_path, monkeypatch):
    """A real peer hello never spares a full retry, or a stale reading hides new room."""
    from lu_machinery.dispatcher import placement

    _isolated_queue(tmp_path, monkeypatch)
    busy = placement.PlacementError("placement_server_ineligible", "peer: load_above_aim")
    first = _queue_submit("peer-head", "--server", "peer", refusal=busy).ticket
    later = _queue_submit("peer-next", "--server", "peer", brief=b"other", refusal=busy).ticket
    reply, probes = _busy_peer(monkeypatch)
    assert queue._still_waiting(later, account_pinned=False)
    assert not probes
    assert queue._still_waiting(first, account_pinned=False)
    assert probes == ["hello"]
    for field, value in (("load_per_cpu", 0.1), ("load_per_cpu", None), ("memory_psi_age_s", 3600), ("protocol_version", 2)):
        with monkeypatch.context() as patch:
            patch.setitem(reply, field, value)
            assert not queue._still_waiting(first, account_pinned=False)


def test_scaled_writer_does_not_keep_a_meter_turn_when_load_also_blocks_it(
        tmp_path, monkeypatch, configured_roots, write_scaler):
    """A writer blocked by both load and its meter must give up its turn so other hosts can use it."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery.dispatcher import pool_selector
    from lu_machinery.orchestration import dispatch_admission as admission

    _isolated_queue(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    budget = {"generated_at": (now - timedelta(seconds=5)).isoformat(), "pools": {"codex:b": {
        "status": "cool", "used_pct": 40.0, "window_started_at": (now - timedelta(hours=42)).isoformat(),
        "weekly_resets_at": (now + timedelta(hours=126)).isoformat(), "target_reason": "reset"}}}
    line = admission._meter_line("codex:b", budget, now)
    refusal = _capacity_refusal("subscription", meter="codex:b", meter_defer="ahead_of_line", meter_line=line)
    job = _queue_submit("line", "--server", "main", refusal=refusal).ticket
    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    assert job["holds_turn"] and queue._still_waiting(job, account_pinned=True)
    followers = [_queue_submit(name, "--server", "main", brief=name.encode(), refusal=refusal).ticket
                 for name in ("second", "third")]
    write_scaler.inputs.load = 2
    # In reverse wake order, each writer must release its turn on this tick even with an earlier turn holder.
    for waiting in reversed([job, *followers]):
        assert not queue._still_waiting(waiting, account_pinned=True)
    mixed = {**job, "holds_turn": False, "waits_for": ["load", "subscription_pace"]}
    assert queue._still_waiting(mixed, account_pinned=True)
    write_scaler.inputs.load = 0
    assert not queue._still_waiting(mixed, account_pinned=True)
    write_scaler.inputs.load = None
    assert not queue._still_waiting(job, account_pinned=True)


# Each case goes through the queue's refusal hook and the detached waiter's normal pause.
_WAIT = (
    "does_not_fit", "below_memory_floor", "memory_pressure_high", "load_above_aim", "disk_busy", "cpu_busy", "pressure_unknown",
    "load_unknown", "disk_unknown", "snapshot_missing", "snapshot_stale", "hello_mismatch", "quarantined",
    "repositories_unreported", "models_unreported", "accounts_unreported", "queue_order",
    "git_timeout", "commit_fetch_failed", "server_closed",
)
_OUTAGES = ("can_run_unknown", "can_run_timeout", "placement_unreachable")
_FAIL = (
    "placement_disabled", "placement_hello_refused", "placement_class_unsupported", "placement_requires_main",
    "placement_sources_unavailable", "placement_weight_invalid", "placement_canary_refused", "placement_settings_invalid",
    "placement_request_invalid", "placement_creator_identity_unavailable", "systemd_unavailable",
    "unknown", "manual_only", "class_not_placeable", "sources_unavailable", "disk_full", "repository_missing",
    "model_missing", "account_binding_missing", "placed_site_deps_invalid", "commit_missing", "commit_unreadable",
    "origin_unknown", "origin_fetch_unsupported", "commit_import_failed", "commit_export_failed",
    "interpreter_path_unsafe", "verb_unknown", "review_test_environment_unavailable", "review_test_environment_stale",
    "push_gate_missing", "push_gate_unreadable", "push_gate_not_executable", "push_gate_differs",
)


def test_every_peer_placement_reason_has_one_queue_policy():
    """Adding a rejection to the placement decision without deciding what its waiter should do goes unnoticed."""
    import ast
    import inspect
    import textwrap

    from lu_machinery.dispatcher import git, hands_serve, hands_ssh, host_admission, placement

    # Inspect the emitters independently of the queue. Include conditional returns, formatted
    # details, refusals at reservation, and the peer's exact-commit check.
    reasons = set()

    def collect(value):
        if isinstance(value, ast.IfExp):
            collect(value.body)
            collect(value.orelse)
        elif isinstance(value, ast.JoinedStr):
            for part in value.values:
                if isinstance(part, ast.Constant):
                    collect(part)
                    break
        elif isinstance(value, ast.Constant) and isinstance(value.value, str):
            if code := value.value.removeprefix(": ").partition(":")[0]:
                reasons.add(code)

    host = hands_serve.Host
    for function in (placement.place, placement._missing_capability, placement._snapshot_pressure_refusal,
                     placement.load_refusal, placement.disk_refusal, placement.reserve_slot,
                     host_admission.plan_placement, host_admission.confirm_placement,
                     host.can_run, host._systemd, host.check_can_run, host._site_dependencies, host.import_head,
                     hands_serve._fetch_commits, hands_ssh.SshHands.import_head, git.push_gate_refusal, git._hooks_refusal):
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(function)))):
            if isinstance(node, ast.Assign):
                target = node.targets[0]
                if ((isinstance(target, ast.Name) and target.id in {"shared", "reason"})
                        or (isinstance(target, ast.Subscript) and ast.unparse(target.value) == "refused")):
                    collect(node.value)
            elif isinstance(node, ast.Return):
                collect(node.value)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "reason":
                        collect(value)
            elif isinstance(node, ast.Call) and node.args:
                name = ast.unparse(node.func).split(".")[-1]
                if name in {"PlacementError", "PeerSlotLost", "Refusal", "HandsRefused", "unavailable"}:
                    collect(node.args[0])
                    if isinstance(node.args[0], ast.Constant) and node.args[0].value == "placement_server_ineligible":
                        collect(node.args[1])
    wait, fail = queue.PEER_REFUSALS["wait"], queue.PEER_REFUSALS["fail"]
    assert reasons - {"placement_server_ineligible", "fetched"} <= wait | fail
    assert wait.isdisjoint(fail)
    assert wait | fail == set(_WAIT + _OUTAGES + _FAIL)


@pytest.fixture
def peer_wait(tmp_path, monkeypatch):
    """Run the same waiter again from disk, with deterministic ticks and isolated mail."""
    import contextlib
    import io
    import sys
    from datetime import timedelta
    from types import SimpleNamespace

    from lu_machinery.dispatcher import admission, cli, item_owner, placement, store
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.fleet_comms import authority

    isolated = _isolated_queue(tmp_path, monkeypatch)
    first = _queue_submit("pinned", "--server", "peer", "--initiator", "orderer", refusal=_capacity_refusal()).ticket
    state = SimpleNamespace(ticket=first, messages=[], elapsed=0, start=queue.datetime.now(queue.UTC))
    monkeypatch.setattr(item_owner, "_live", lambda name: name == "orderer")
    monkeypatch.setattr(authority, "open_authority_service", lambda: contextlib.nullcontext(
        SimpleNamespace(publish_message=lambda **kw: state.messages.append(kw) or SimpleNamespace(message_id="sent"))))
    monkeypatch.setattr(queue, "_still_waiting", lambda *a, **k: True)

    def now():
        return (state.start + timedelta(seconds=state.elapsed)).isoformat()

    monkeypatch.setattr(store, "now", now)

    def refuse(code):
        monkeypatch.setenv(queue.TICKET_ENV, f"{first['file']}:{first['run_nonce']}")
        submission = queue.Submission([])
        args = cli.build_parser().parse_args(["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol"])
        try:
            with admission.record_refusal(args, "codex", StartRefusal.ELIGIBILITY, submission=submission):
                if code.startswith("placement_") or code == "server_closed":
                    raise placement.PlacementError(code)
                raise placement.PlacementError("placement_server_ineligible", f"peer: {code}")
        except queue.Queued as queued:
            return queued.report()
        except placement.PlacementError:
            return 2

    def tick(*, ends=False):
        monkeypatch.setattr(sys, "stdin", io.StringIO(isolated.spawned[0].stdin.sent.decode()))
        pauses = iter([None])
        monkeypatch.setattr(queue, "_pause", lambda *_: next(pauses))
        with contextlib.nullcontext() if ends else pytest.raises(StopIteration):
            queue.main([first["file"], first["run_nonce"]])

    state.refuse, state.tick = refuse, tick
    return state


@pytest.mark.parametrize("reason", _WAIT)
def test_same_peer_refusal_waits_in_place_and_notifies_once_after_an_hour(peer_wait, reason, monkeypatch):
    """A retry drops the start, resets its age, misses the warning or blocks unrelated commits behind a fetch."""
    from lu_machinery.dispatcher import placement, store

    w = peer_wait
    if reason == "server_closed":
        monkeypatch.setattr(placement, "closed_servers", lambda: {"peer": (w.start + timedelta(hours=2)).isoformat()})
    w.elapsed = 90
    assert w.refuse(reason) == os.EX_TEMPFAIL
    w.elapsed += 3599
    assert w.refuse(reason) == os.EX_TEMPFAIL
    w.tick()
    assert not w.messages
    w.elapsed += 1
    w.tick()
    w.tick()  # a fresh waiter, with only the saved ticket to tell it the message was sent
    [message] = w.messages
    assert message["recipients"] == ["orderer"] and reason in message["body"] and "pinned" in message["body"]
    [ticket] = queue.tickets()
    assert ticket["queued_at"] == w.ticket["queued_at"] and ticket["run_nonce"] == w.ticket["run_nonce"]
    assert ticket["tries"] == 2 and ticket["limits"] == [reason]
    assert store.list_tasks() == []
    if reason not in {"git_timeout", "commit_fetch_failed"}:
        assert ticket["holds_back"]


def test_a_server_that_swings_between_busy_readings_still_warns_after_an_hour(peer_wait):
    """Each new word for the same full server restarts the hour, so a job can wait for days without a notice."""
    w = peer_wait
    assert w.refuse("load_above_aim") == os.EX_TEMPFAIL
    since = queue.find("pinned")["limits_since"]
    for word in ("disk_busy", "cpu_busy", "disk_busy"):
        w.elapsed += 1200
        assert w.refuse(word) == os.EX_TEMPFAIL
        shown = queue.find("pinned")
        assert (shown["limits"], shown["limits_since"]) == ([word], since)
    w.tick()
    [message] = w.messages
    assert "disk_busy" in message["body"]
    w.elapsed += 60
    assert w.refuse("does_not_fit") == os.EX_TEMPFAIL
    assert queue.find("pinned")["limits_since"] > since


def test_closure_during_a_cheap_wait_replaces_the_old_warning_and_resets_its_age(peer_wait, monkeypatch):
    """A sleeping waiter reports the stale reading during maintenance or charges the outage to the next reading."""
    from lu_machinery.dispatcher import placement

    w = peer_wait
    assert w.refuse("snapshot_stale") == os.EX_TEMPFAIL
    closed = {"peer": (w.start + timedelta(hours=2)).isoformat()}
    monkeypatch.setattr(placement, "closed_servers", lambda: closed)
    w.elapsed = 3600
    w.tick()
    assert not w.messages and queue.find("pinned")["limits"] == ["server_closed"]
    closed.clear()
    w.elapsed += 3600
    w.tick()
    assert w.refuse("snapshot_stale") == os.EX_TEMPFAIL
    w.tick()
    assert not w.messages
    w.elapsed += 3600
    w.tick()
    assert len(w.messages) == 1 and "snapshot_stale" in w.messages[0]["body"]


@pytest.mark.parametrize("silent_first", [False, True])
def test_reopening_refreshes_the_reason_and_hour_notice_even_behind_an_earlier_waiter(tmp_path, monkeypatch, silent_first):
    """A later ticket keeps an expired closure or outage deadline and loses its notice or its next grace."""
    from types import SimpleNamespace

    from lu_machinery.dispatcher import placement, store

    _isolated_queue(tmp_path, monkeypatch)
    now = datetime.now(UTC)

    def clock():
        return now.isoformat()

    def monotonic():
        return now.timestamp()

    def missed_hello(ticket):
        task = ticket["task_id"]
        monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
        lost = placement.PlacementError("placement_unreachable")
        with monkeypatch.context() as tick:
            tick.setattr(queue, "time", SimpleNamespace(monotonic=monotonic))
            assert _queue_submit(task, "--server", "peer", brief=task.encode(), refusal=lost).report() == os.EX_TEMPFAIL

    monkeypatch.setattr(store, "now", clock)
    closed = {"peer": (now + timedelta(minutes=5)).isoformat()}
    monkeypatch.setattr(placement, "closed_servers", lambda: closed)
    notices = []
    monkeypatch.setattr(queue, "_notify", lambda t, event, reason: notices.append((t["task_id"], reason)) or True)
    for task in ("first", "later"):
        _queue_submit(task, "--server", "peer", brief=task.encode(), refusal=placement.PlacementError("server_closed"))
        now += timedelta(seconds=1)
    closed.clear()
    now += timedelta(minutes=5)
    _busy_peer(monkeypatch)
    if silent_first:
        for ticket in queue.tickets():
            assert not queue._still_waiting(ticket, account_pinned=False)
            missed_hello(ticket)
        now += timedelta(seconds=30)
    for ticket in queue.tickets():
        if not queue._still_waiting(ticket, account_pinned=False):
            task = ticket["task_id"]
            monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
            busy = placement.PlacementError("placement_server_ineligible", "peer: load_above_aim")
            _queue_submit(task, "--server", "peer", brief=task.encode(), refusal=busy,
                          decision=placement.Decision("peer", "explicit"))
    now += timedelta(hours=1)
    for _ in range(2):
        for ticket in queue.tickets():
            assert queue._still_waiting(ticket, account_pinned=False)
            queue._warn_if_due(ticket, closed)
    assert notices == [("first", "load_above_aim"), ("later", "queue_order")]
    queue.cancel("first")
    missed_hello(queue.waiting("later"))


@pytest.mark.parametrize("reason", ["can_run_unknown", "can_run_timeout", "git_timeout", "commit_fetch_failed"])
def test_a_missing_commit_answer_does_not_block_another_pinned_job(peer_wait, reason):
    from lu_machinery.dispatcher import placement, store

    assert peer_wait.refuse(reason) == os.EX_TEMPFAIL
    peer = placement.Decision("peer", "chosen", {"peer": 1.0}, {})
    _queue_submit("other", "--server", "peer", brief=b"another job", decision=peer)
    assert store.read("other")["status"] == "spawning"
    assert queue.waiting("pinned")["run_nonce"] == peer_wait.ticket["run_nonce"]


@pytest.mark.parametrize("reason", _OUTAGES)
def test_a_peer_answer_resets_the_outage_grace_then_silence_ends_with_one_notice(peer_wait, monkeypatch, reason):
    """The first outage spends the second outage's grace, or silence expires without notifying the orderer."""
    from types import SimpleNamespace

    from lu_machinery.dispatcher import store

    w = peer_wait
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: w.elapsed))
    assert w.refuse(reason) == os.EX_TEMPFAIL
    w.elapsed = 590
    assert w.refuse("snapshot_stale") == os.EX_TEMPFAIL
    w.elapsed = 601
    assert w.refuse(reason) == os.EX_TEMPFAIL
    w.elapsed += 599
    assert w.refuse(reason) == os.EX_TEMPFAIL
    assert not w.messages and not store.list_tasks()

    def attempt(*_):
        assert w.refuse(reason) == 2
        return subprocess.CompletedProcess([], 2, b"", reason.encode())

    w.elapsed += 1
    monkeypatch.setattr(queue, "_still_waiting", lambda *a, **k: False)
    monkeypatch.setattr(queue, "_attempt", attempt)
    w.tick(ends=True)
    [message] = w.messages
    assert store.read("pinned")["status"] == "failed"
    assert message["recipients"] == ["orderer"] and reason in message["body"]


@pytest.mark.parametrize("reason", (*_FAIL, "new_code: load_above_aim",
                                    "placed_site_deps_invalid: package-lock.json checksum differs. Do not retry this head"))
def test_hard_peer_refusal_ends_and_tells_the_submitter_once(peer_wait, monkeypatch, reason):
    """The queue silently drops an invalid order, or treats a diagnostic's last word as a temporary refusal."""
    from lu_machinery.dispatcher import store

    w = peer_wait
    monkeypatch.setattr(queue, "_still_waiting", lambda *a, **k: False)

    def attempt(*_):
        assert w.refuse(reason) == 2
        return subprocess.CompletedProcess([], 2, b"", f"dispatcher: {reason}".encode())

    monkeypatch.setattr(queue, "_attempt", attempt)
    w.tick(ends=True)
    assert not queue.tickets()
    [record] = store.list_tasks()
    assert record["status"] == "failed" and reason in record["error"]
    [message] = w.messages
    assert message["recipients"] == ["orderer"] and reason.partition(":")[0] in message["body"]


def test_a_lost_notice_receipt_reuses_the_fleet_key_and_a_new_wait_gets_its_own(peer_wait, monkeypatch, tmp_path):
    """A ticket write lost after Fleet committed either duplicates the alert or silences later waits."""
    from lu_machinery.fleet_comms import authority

    def mailbox():
        return authority.AuthorityService(root=tmp_path / "mail")

    def deliveries():
        with mailbox() as service:
            return service.claim_deliveries("orderer", "reader", lease_seconds=60, max_attempts=3)

    monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset({"orderer"}), True))
    monkeypatch.setattr(authority, "open_authority_service", mailbox)
    w = peer_wait
    assert w.refuse("snapshot_stale") == os.EX_TEMPFAIL
    w.elapsed += 3600
    with monkeypatch.context() as lost:
        lost.setattr(queue, "_save", lambda *_: (_ for _ in ()).throw(OSError("lost receipt")))
        w.tick()
    # Fleet already delivered to the original seat. Resolving a successor must not leave the replay pending.
    with monkeypatch.context() as changed:
        from lu_machinery.dispatcher import item_owner

        changed.setattr(item_owner, "seat_for", lambda *_: "successor")
        changed.setattr(authority, "_load_roster", lambda: (frozenset({"orderer", "successor"}), True))
        w.tick()
    assert queue.tickets()[0]["wait_notified"]
    assert len(deliveries()) == 1
    assert w.refuse("load_above_aim") == os.EX_TEMPFAIL
    w.tick()
    assert len(deliveries()) == 1
    w.elapsed += 3600
    w.tick()
    assert len(deliveries()) == 2


def test_a_failed_notice_retries_without_resubmitting_the_start(peer_wait, monkeypatch):
    """Fleet can be unavailable when the queued start fails. Its terminal record must already be visible."""
    from lu_machinery.dispatcher import store
    from lu_machinery.fleet_comms import authority

    w = peer_wait
    monkeypatch.setattr(queue, "_still_waiting", lambda *a, **k: False)
    attempts = []
    service = authority.open_authority_service

    def attempt(*_):
        attempts.append(w.refuse("repository_missing"))
        return subprocess.CompletedProcess([], 2, b"", b"repository_missing")

    def flaky_mail():
        assert store.read("pinned")["status"] == "failed"
        monkeypatch.setattr(authority, "open_authority_service", service)
        raise OSError("temporarily unavailable")

    monkeypatch.setattr(authority, "open_authority_service", flaky_mail)
    monkeypatch.setattr(queue, "_attempt", attempt)
    w.tick()
    with queue._locked():
        queue._sweep()  # another submission sees the failed record before the notice succeeds
    w.tick(ends=True)
    assert attempts == [2] and len(w.messages) == 1 and not queue.tickets()


@pytest.mark.parametrize("failure", ["supervisor", "waiter", "retry", "interrupted"])
def test_queued_failure_tells_the_successor_once_even_if_swept(peer_wait, monkeypatch, failure):
    """A competing sweep consumes a failed launch record or lost waiter without telling the new owner."""
    from lu_machinery.dispatcher import item_owner, lineage, store

    w = peer_wait
    monkeypatch.setattr(item_owner, "_live", lambda name: name == "successor")
    monkeypatch.setattr(lineage, "adopter", lambda name: {"task_id": "successor"})
    store._write(store.record_path("orderer"), {"task_id": "orderer", "status": "done", "orchestrator": {}})
    if failure == "interrupted":
        # A watcher sees the initial ticket after the submitter dies before publishing its byte range.
        assert not queue._ready(w.ticket, [w.ticket], True, {})
        expected = "queue_waiter_lost"
    elif failure == "waiter":
        queue._save({**w.ticket, "process_start": "gone"})
        expected = "queue_waiter_lost"
    else:
        expected = "queue_retry_failed" if failure == "retry" else "worker_memory_cap_unverified"

        def attempt(*_):
            if failure == "retry":
                raise FileNotFoundError("private-path")
            store._write(store.record_path("pinned"), {
                "task_id": "pinned", "run_nonce": w.ticket["run_nonce"], "status": "failed", "pid": None,
                "never_started_reason": "worker_placement", "returncode_reason": "dispatch_fallback_refused",
                "error": f"{expected}: FileNotFoundError: private-path",
            })
            assert queue.find("pinned") is None
            with queue._locked():
                queue._sweep()
            return subprocess.CompletedProcess([], 2, b"", b"private-stderr")

        monkeypatch.setattr(queue, "_still_waiting", lambda *a, **k: False)
        monkeypatch.setattr(queue, "_attempt", attempt)
        w.tick(ends=True)
    assert queue.find("pinned") is None and not queue.tickets()
    [message] = w.messages
    assert message["recipients"] == ["successor"]
    assert expected in message["body"] and "private" not in message["body"]


@pytest.mark.parametrize("brief", [b"work", b"corrected", None], ids=["same", "corrected", "prepared"])
def test_resubmission_during_failure_notice_does_not_join_the_ended_run(peer_wait, monkeypatch, brief):
    """Reusing a failed id while Fleet is busy loses the new order when the old waiter cleans up."""
    from lu_machinery.dispatcher import store
    from lu_machinery.fleet_comms import authority

    w = peer_wait
    monkeypatch.setattr(queue, "_still_waiting", lambda *a, **k: False)
    service = authority.open_authority_service
    replacements = []

    def attempt(*_):
        assert w.refuse("repository_missing") == 2
        return subprocess.CompletedProcess([], 2, b"", b"repository_missing")

    def while_delivering():
        assert store.read("pinned")["status"] == "failed"
        task_id = "pinned"
        if brief is None:
            from tests.dispatcher.test_prepared_work import _hand_in

            assert not _hand_in(task_id=task_id)["joined"]
            task_id = "another"
        replacements.append(_queue_submit(task_id, "--server", "peer", "--initiator", "orderer", brief=brief or b"work",
                                          refusal=_capacity_refusal()))
        return service()

    monkeypatch.setattr(queue, "_attempt", attempt)
    monkeypatch.setattr(authority, "open_authority_service", while_delivering)
    w.tick(ends=True)
    [replacement] = replacements
    assert not replacement.joined and replacement.ticket["run_nonce"] != w.ticket["run_nonce"]
    assert queue.waiting("another" if brief is None else "pinned") == replacement.ticket
    assert len(w.messages) == 1 and "repository_missing" in w.messages[0]["body"]


def test_shared_waiter_survives_kill_during_try_and_cancel_on_either_side_of_a_hold(host):
    """Losing one poller must not drop its line, repeat an in-flight try or undo cancellation."""
    root = host.repo.parent
    gate, ready, launches = root / "gate", root / "ready", root / "launches"
    with (host.repo / "lu_machinery/dispatcher/git.py").open("a") as overlay:
        overlay.write(f"""
_create = create_worktree
def create_worktree(*args, **kwargs):
    import fcntl
    _create(*args, **kwargs)
    with open({str(gate)!r}) as lock:
        Path({str(ready)!r}).touch()
        fcntl.flock(lock, fcntl.LOCK_SH)
""")
    provider = host.repo / "lu_machinery/dispatcher/providers/codex.py"
    provider.write_text(provider.read_text().replace("def main():", f"""def main():
    with open({str(launches)!r}, "a") as launched:
        print(os.getpid(), file=launched)"""))

    def line():
        return queue.tickets(host.tasks)

    tasks = []
    for name in ("during", "waiting", "next", "last"):
        tasks.append(tuple(host.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "workspace-write",
                                    "--task-id", name, "--prompt", "-", stdin=f"work for {name}").stdout.split()))
    assert len({t["pid"] for t in line()}) == 1
    pid = line()[0]["pid"]
    assert json.loads(host.cli("cancel", "waiting").stdout)["status"] == "cancelled"
    with gate.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        host.limit(2)
        wait_until(ready.exists, timeout=30)
        assert json.loads((host.tasks / "during.json").read_text())["status"] == "spawning"
        # A second slot can be taken while the first is still preparing its tree.
        wait_until((host.tasks / "next.json").exists, timeout=20)
        assert not (host.tasks / "last.json").exists()
        os.kill(pid, signal.SIGKILL)
        wait_until(lambda: bool(line()) and all(t["pid"] != pid for t in line()), timeout=20)
        host.cli("cancel", "during")
    for task, nonce in tasks:
        result = json.loads(host.cli("wait", task, "--run-nonce", nonce, "--timeout", "20",
                                     "--poll-interval", "0.05", expected=1).stdout)
        assert result["run_nonce"] == nonce
        if task == "during":
            # A tree already exists. The setup refusal keeps the record that owns it.
            assert result["status"] == "failed" and queue._CANCELLED in result["error"]
        else:
            assert result["status"] == ("cancelled" if task == "waiting" else "no_deliverable"), result.get("error")
    assert len(launches.read_text().splitlines()) == 2
    assert (host.tasks / "next.prompt").read_text().strip().endswith("work for next")
    assert (host.tasks / "last.prompt").read_text().strip().endswith("work for last")
