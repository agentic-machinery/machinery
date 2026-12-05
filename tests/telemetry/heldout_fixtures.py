"""Held-out telemetry fixtures for the Slice 4 workflow proofs (TRACETEL-1128 plan of record).

Five cases in one batch state, built with the real event builders and appended through the real bounded log:

* ``fix``: one task whose dispatch ran (after one failed attempt) and whose review approved, but whose exactly
  bound CI attempt failed.
* ``review``: one PR reviewed at two heads; CI exactly observed a failure at the first head, and no CI run exists
  for the second.
* ``test``: a private repository's CI run with two attempts; the second attempt's JUnit holds two tests in one file
  and only one of them fails. A second run failed with no JUnit staged.
* ``deploy``: settlements before and after a deploy of a known live commit; the failure rate rises after it.
* ``capacity``: one dispatch refused with a recorded admission constraint, one whose refusal reason is unreadable;
  both name the task id their caller requested.
* ``delegation``: an orchestrator turn that settled while handing two live (public) children on, with its typed
  ``settle_cause`` (#1780).
* ``binding`` (#1780): an author whose PR comes from its verified merged delivery, and a failed merge-group run
  bound to that PR's queued head with the ticket of the head's owner.

Every CI event carries its PR-head binding (#1780): runs naming their PR are ``exact``, a head with no run is
``unbound`` with its reason. The ``fix`` CI owner names a ticket, so its CI event carries it.

``python tests/telemetry/heldout_fixtures.py <dir>`` writes them under ``<dir>/batch_state`` relative to now and
prints the inputs a query needs (never the answers), for an independent agent's run.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.telemetry import emit

REPOS = {
    "pub": FleetRepo(key="pub", github="example-org/pub", local_name="pub", role="public-labs"),
    "priv": FleetRepo(key="priv", github="example-org/priv", local_name="priv", role="private-labs"),
}
LIVE_REVISION = "d" * 40
SHA = {name: f"{index:x}" * 40 for index, name in enumerate(
    ("fix", "review_a", "review_b", "test", "tested", "test_other", "group", "author"), start=1)}
TRACE_FIX = {"trace_id": "a1" * 16, "span_id": "b1" * 8}
TRACE_REVIEW = {"trace_id": "a2" * 16, "span_id": "b2" * 8}
TRACE_AUTHOR = {"trace_id": "a3" * 16, "span_id": "b3" * 8}
TICKET = "example-org/pub#1780"
JUNIT_TWO_TESTS = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="2">
<testcase classname="tests.test_widget" name="test_widget_renders" file="tests/test_widget.py"/>
<testcase classname="tests.test_widget" name="test_widget_saves[utf8-name]" file="tests/test_widget.py">
<failure message="AssertionError: hidden text that must never be served">trace</failure></testcase>
</testsuite></testsuites>
"""
JUNIT_ATTEMPT_ONE = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="2">
<testcase classname="tests.test_widget" name="test_widget_renders" file="tests/test_widget.py">
<failure message="first attempt only">trace</failure></testcase>
<testcase classname="tests.test_widget" name="test_widget_saves[utf8-name]" file="tests/test_widget.py"/>
</testsuite></testsuites>
"""


def _ample_disk(_path: Path) -> emit.DiskSpace:
    return emit.DiskSpace(available=1 << 40, total=1 << 41)  # the fixtures test queries, not the free-space reserve


def _append(batch_state: Path, event: dict[str, Any], at: datetime) -> None:
    result = emit.append_event(batch_state, event, now=at, disk=_ample_disk)
    if result != "written":
        raise RuntimeError(f"fixture event not written: {result}")


def _settle(batch_state: Path, at: datetime, public_children: frozenset[str] = frozenset(), **record: Any) -> None:
    _append(batch_state, emit.settlement_event(record, now=at, repos=REPOS, public_children=public_children), at)


def _run(run_id: int, attempt: int, head: str, conclusion: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    run = {"id": run_id, "run_attempt": attempt, "head_sha": head, "status": "completed", "conclusion": conclusion}
    jobs = [{"run_id": run_id, "run_attempt": attempt, "head_sha": head, "conclusion": conclusion}]
    return run, jobs


def _ci(batch_state: Path, at: datetime, *, repo: str, pr: int, head: str, run_id: int | None = None,
        attempt: int = 1, conclusion: str = "failure", owners: tuple[dict[str, Any], ...] = (),
        host_id: str | None = None) -> None:
    runs: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] | None = None
    if run_id is not None:
        run, jobs = _run(run_id, attempt, head, conclusion)
        runs = [run]
    visibility = REPOS[repo].authorized_visibility
    event = emit.ci_result_event(repo=repo, visibility=visibility, pr=pr, pr_head_sha=head, runs=runs,
                                 tested_sha=SHA["tested"] if run_id else None, jobs=jobs,
                                 jobs_attempt=attempt if run_id else None, owners=list(owners), now=at, repos=REPOS,
                                 run_names_pr=True if run_id else None)
    if host_id is not None:
        event["host_id"] = host_id
    _append(batch_state, event, at)


def build(root: Path, now: datetime) -> dict[str, Any]:
    """Write the five cases under ``root/batch_state``; return the query inputs (no answers)."""
    batch_state = root / "batch_state"
    batch_state.mkdir(parents=True, exist_ok=True)
    early = now - timedelta(hours=6)
    deployed_at = now - timedelta(hours=2)

    # fix: a failed first attempt, a successful retry, an approving review, and an exactly bound failing CI attempt.
    fix = {"task_id": "heldout-fix-1", "repo": "pub", "pr": 101, "pinned_head": SHA["fix"], "agent": "claude"}
    _settle(batch_state, early, **fix, run_nonce="n1", status="failed")
    retry_at = early + timedelta(minutes=10)
    retry = emit.settlement_event({**fix, "run_nonce": "n2", "status": "done", **TRACE_FIX}, now=retry_at, repos=REPOS)
    _append(batch_state, {**retry, "host_id": "host-alpha"}, retry_at)
    review_task = {"task_id": "heldout-fix-1-review", "run_nonce": "r1", "repo": "pub", "parent_task_id": fix["task_id"]}
    reviewed_at = early + timedelta(minutes=20)
    review = emit.review_round_event(review_task, pr=101, reviewed_sha=SHA["fix"], review_round=1,
                                    verdict="APPROVED", now=reviewed_at, repos=REPOS)
    _append(batch_state, {**review, "host_id": "host-beta"}, reviewed_at)
    owner = {"pr": 101, "head_sha": SHA["fix"], "repo": "pub", "ticket": TICKET, **TRACE_FIX}
    _ci(batch_state, early + timedelta(minutes=30), repo="pub", pr=101, head=SHA["fix"], run_id=5101,
        conclusion="failure", owners=(owner,), host_id="host-beta")

    # review: CI observed a failure at the first reviewed head; nothing ran at the second.
    for round_number, head, verdict in ((1, SHA["review_a"], "CHANGES_REQUESTED"), (2, SHA["review_b"], "APPROVED")):
        at = early + timedelta(minutes=40 + round_number)
        record = {"task_id": f"heldout-review-r{round_number}", "run_nonce": f"rv{round_number}", "repo": "pub",
                  **TRACE_REVIEW}
        _append(batch_state, emit.review_round_event(record, pr=102, reviewed_sha=head, review_round=round_number,
                                                     verdict=verdict, now=at, repos=REPOS), at)
    _ci(batch_state, early + timedelta(minutes=45), repo="pub", pr=102, head=SHA["review_a"], run_id=5102)
    _ci(batch_state, early + timedelta(minutes=46), repo="pub", pr=102, head=SHA["review_b"])  # no run: missing

    # test: a private repository's run 9001, two attempts; attempt 2 is the newest. Run 9002 failed, no JUnit.
    for attempt in (1, 2):
        _ci(batch_state, early + timedelta(minutes=50 + attempt), repo="priv", pr=103, head=SHA["test"],
            run_id=9001, attempt=attempt)
    _ci(batch_state, early + timedelta(minutes=55), repo="priv", pr=104, head=SHA["test_other"], run_id=9002)
    junit = batch_state / "telemetry" / "junit" / "priv" / "9001"
    for attempt, text in ((1, JUNIT_ATTEMPT_ONE), (2, JUNIT_TWO_TESTS)):
        (junit / str(attempt)).mkdir(parents=True)
        (junit / str(attempt) / "pytest-junit-shard-1.xml").write_text(text, encoding="utf-8")

    # deploy: six settlements in each window; none failed before the deploy, three after it.
    for index in range(6):
        before = deployed_at - timedelta(minutes=100 - index * 10)
        after = deployed_at + timedelta(minutes=10 + index * 10)
        _settle(batch_state, before, task_id=f"heldout-deploy-before-{index}", run_nonce="d", status="done",
                repo="pub")
        _settle(batch_state, after, task_id=f"heldout-deploy-after-{index}", run_nonce="d",
                status="failed" if index % 2 else "done", repo="pub")

    # capacity: a recorded admission constraint and a refusal whose reason cannot be read.
    _settle(batch_state, early + timedelta(minutes=58), task_id="heldout-capacity-1", run_nonce="c1",
            status="failed", never_started_reason="admission_capacity", repo="priv",
            requested_task_id="heldout-capacity-asked-1")
    _settle(batch_state, early + timedelta(minutes=59), task_id="heldout-capacity-2", run_nonce="c2",
            status="failed", never_started_reason="pool-exhausted-legacy-text", repo="priv",
            requested_task_id="heldout-capacity-asked-2")

    # delegation: an orchestrator turn settles while two public children it dispatched still run.
    children = ["heldout-turn-1-a", "heldout-turn-1-b"]
    _settle(batch_state, early + timedelta(minutes=60), public_children=frozenset(children), task_id="heldout-turn-1",
            run_nonce="t1", status="no_deliverable", repo="pub", orchestrator={"stream": "heldout"},
            orphaned_child_tasks=children, no_deliverable_reason="orchestrator_orphaned_children: live children")

    # binding: an author's PR from its merged delivery, and a failed merge-group run of that PR's queued head.
    author = {"task_id": "heldout-author-1", "repo": "pub", "ticket": TICKET, **TRACE_AUTHOR}
    _settle(batch_state, early + timedelta(minutes=61), **author, run_nonce="a1", status="done",
            delivery_pr="example-org/pub#105", delivery_prs=["example-org/pub#105"])
    group_run, group_jobs = _run(7105, 1, SHA["group"], "failure")
    at = early + timedelta(minutes=62)
    _append(batch_state, emit.merge_group_event(
        repo="pub", visibility="public", run=group_run, jobs=group_jobs, jobs_attempt=1, receipt=None,
        owners=[{**author, "pr": 105, "head_sha": SHA["author"]}], now=at, repos=REPOS, pr=105,
        head_sha=SHA["author"]), at)

    return {
        "batch_state": str(batch_state),
        "fix": {"task_id": fix["task_id"]},
        "review": {"repo": "pub", "pr": 102},
        "test": {"repo": "priv", "run_id": 9001, "also_failed_run_id": 9002},
        "deploy": {"deployed_at": deployed_at.isoformat(timespec="seconds"), "live_revision": LIVE_REVISION,
                   "expected_sha": LIVE_REVISION},
        "capacity": {"task_ids": ["heldout-capacity-1", "heldout-capacity-2"]},
        "delegation": {"task_id": "heldout-turn-1"},
        "binding": {"task_id": "heldout-author-1", "repo": "pub", "pr": 105, "merge_group_run_id": 7105},
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: heldout_fixtures.py <empty output dir>", file=sys.stderr)
        return 2
    root = Path(argv[0])
    print(json.dumps(build(root, datetime.now(UTC)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
