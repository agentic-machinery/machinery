"""A queued start with real dispatch processes (#2996); the queue's own rules are in tests/orchestration."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess

import pytest

from lu_machinery.dispatcher import queue, worker
from lu_machinery.orchestration.fleet_repos import load_fleet_repos
from tests.dispatcher.conftest import run_git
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


def test_a_resumed_start_is_refused_at_once(host):
    """Defect class: a release-pause resume, which reads its task's record at once, gets a queued start and cancels it."""
    head = run_git(host.repo, "rev-parse", "main")
    run_git(host.remote, "branch", "paused", "main")
    refused = host.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "workspace-write", "--prompt", "x",
                       "--branch", "paused", "--expected-head", head, expected=3)
    assert "live write workers" in refused.stderr and refused.stdout == ""
    assert not (host.tasks / "admission-queue").exists()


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
