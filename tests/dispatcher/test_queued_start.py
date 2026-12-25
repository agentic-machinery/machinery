"""A queued start with real dispatch processes (#2996); the queue's own rules are in tests/orchestration."""

from __future__ import annotations

import argparse
import json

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
