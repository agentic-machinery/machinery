"""The five held-out workflow decisions of plan Slice 4, answered by ``telemetry.query`` (TRACETEL-1128).

Each test names the wrong decision it catches. The fixtures live in ``heldout_fixtures.py``; the independent
agent run recorded in the PR body used the same builder and only the CLI.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    return fixtures.build(tmp_path, NOW)


def _read(built: dict, caller: query.Caller = query.TRUSTED_CALLER) -> query._Read:
    return query.open_read(Path(built["batch_state"]), caller, repos=fixtures.REPOS)


def test_fix_names_ci_as_the_failed_stage_not_the_retried_run(built: dict) -> None:
    """Defect class: a superseded run failure, or an approving review, is reported as the stage to fix."""
    result = query.trace(_read(built), built["fix"]["task_id"])["result"]
    assert result["stages"] == {"run": "ok", "review": "approved", "ci": "failed"}
    assert result["failed_stage"] == "ci"
    assert [entry["stage"] for entry in result["timeline"]] == ["run", "run", "review", "ci"]


def test_review_separates_an_observed_trigger_from_missing_coverage(built: dict) -> None:
    """Defect class: a head with no CI run reads as passing, or as the same evidence as an observed failure."""
    heads = query.triggers(_read(built), "pub", 102)["result"]["heads"]
    assert [(row["head_sha"], row["evidence"]) for row in heads] == [
        (fixtures.SHA["review_a"], "observed_trigger"), (fixtures.SHA["review_b"], "missing_coverage")]
    assert heads[0]["triggering_runs"] == [{"run_id": 5102, "run_attempt": 1, "event_type": "ci.result",
                                            "conclusion": "failure"}]


def test_test_names_the_one_failing_test_of_two_in_one_file_from_the_newest_attempt(built: dict) -> None:
    """Defect class: the module (not the test), the first attempt's failure, or a parameterized id is served."""
    document = query.tests(_read(built), "priv", 9001, junit=query.junit_root(Path(built["batch_state"])))
    result = document["result"]
    assert result["run_attempt"] == 2 and result["recorded_attempts"] == [1, 2]
    assert result["failing_tests"] == ["tests/test_widget.py::test_widget_saves"]
    assert result["test_counts"] == {"passed": 1, "failed": 1, "error": 0, "skipped": 0}
    assert "hidden text" not in json.dumps(document) and "utf8-name" not in json.dumps(document)
    missing = query.tests(_read(built), "priv", 9002, junit=query.junit_root(Path(built["batch_state"])))["result"]
    assert missing["evidence"] == "missing_junit" and missing["queue_missing_junit_run_ids"] == [9002]
    assert missing["failing_tests"] == [] and missing["test_counts"] is None


def test_deploy_flags_a_regression_against_the_live_commit_and_baseline(built: dict) -> None:
    """Defect class: a failure rise after a deploy is missed, or a verdict is given without the live revision."""
    deploy = built["deploy"]
    result = query.deploy_check(_read(built), deployed_at=deploy["deployed_at"], live_revision=deploy["live_revision"],
                                expected_sha=deploy["expected_sha"])["result"]
    assert result["verdict"] == "regression" and result["live_matches_expected"] is True
    assert (result["baseline"]["judged"], result["baseline"]["failed"]) == (6, 0)
    assert (result["after"]["judged"], result["after"]["failed"]) == (6, 3)
    unknown = query.deploy_check(_read(built), deployed_at=deploy["deployed_at"], live_revision=None)["result"]
    assert unknown["verdict"] == "unknown" and unknown["live_revision_state"] == "unknown"


def test_capacity_separates_a_recorded_constraint_from_unknown(built: dict) -> None:
    """Defect class: an unreadable refusal reason is counted as a known constraint, or as no constraint."""
    first, second = built["capacity"]["task_ids"]
    assert query.capacity(_read(built), task_id=first)["result"]["attempts"][0] | {"ts": None} == {
        "run_nonce": "c1", "ts": None, "status": "failed", "admission": "constraint_recorded",
        "constraint": "admission_capacity", "host_id": "unknown"}
    assert query.capacity(_read(built), task_id=second)["result"]["latest"] == "unknown"


def test_delegated_no_deliverable_is_excluded_from_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a turn that leaves live children is counted as a failed delivery."""
    batch_state = tmp_path
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    at = NOW - timedelta(minutes=10)
    base = emit_mod.settlement_event(
        {"task_id": "driver-turn", "run_nonce": "current", "status": "no_deliverable", "repo": "pub"},
        now=at, repos=fixtures.REPOS,
    )
    settlements = [
        {**base, "delegated_children": ["active-child"]},
        {**base, "run_nonce": "typed", "settle_cause": "orchestrator_orphaned_children"},
        {**base, "run_nonce": "legacy", "error": "orchestrator_orphaned_children: live children remain"},
        {**base, "task_id": "typed-failure", "run_nonce": "failed", "settle_cause": "no_commits"},
    ]
    fixtures._settle(batch_state, at, task_id="legacy-unknown", run_nonce="unknown",
                     status="no_deliverable", repo="pub")
    fixtures._settle(batch_state, at, task_id="genuine-failure", run_nonce="failed", status="failed", repo="pub")
    original = query.reader.events

    def read_events(*args, **kwargs):
        yield from original(*args, **kwargs)
        if args[1] == emit_mod.PUBLIC:
            yield from settlements

    monkeypatch.setattr(query.reader, "events", read_events)
    read = query.open_read(batch_state, query.TRUSTED_CALLER, repos=fixtures.REPOS)
    result = query.errors(read, hours=1)["result"]
    assert result["delegated"] == 3
    assert result["failures_by_code"]["run:no_commits"] == 1
    assert result["unknown_by_reason"]["settlement_cause_not_recorded"] == 1
    assert not any(event.get("task_id") in {"driver-turn", "legacy-unknown"} for event in result["failures"])
    assert any(event.get("task_id") == "genuine-failure" and event["failure_code"] == "failed"
               for event in result["failures"])
    assert query.trace(read, "driver-turn")["result"]["stages"]["run"] == "delegated"


def test_review_verdicts_have_their_own_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a reviewer requesting changes or recording a blocked verdict inflates failure counts."""
    batch_state = tmp_path
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    at = NOW - timedelta(minutes=5)
    for index, verdict in enumerate(("APPROVED", "CHANGES_REQUESTED", "BLOCKED"), start=1):
        fixtures._append(batch_state, emit_mod.review_round_event(
            {"task_id": f"verdict-{index}", "run_nonce": "r", "repo": "pub"},
            pr=199, reviewed_sha=fixtures.SHA["fix"], review_round=index, verdict=verdict, now=at,
            repos=fixtures.REPOS,
        ), at)
    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=fixtures.REPOS)
    result = query.errors(read, hours=1)["result"]
    assert result["review_outcomes"] == {"approved": 1, "changes_requested": 1, "unrecorded": 1}
    assert "review" not in result["failures_by_stage"]


def test_ticket_pr_and_task_find_the_same_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: querying a recorded ticket or PR loses the author, reviewed heads, CI or landing."""
    batch_state = tmp_path
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    at = NOW - timedelta(minutes=15)
    ticket = "example-org/pub#1780"
    pr = 198
    heads = [fixtures.SHA["review_a"], fixtures.SHA["review_b"]]
    fixtures._settle(batch_state, at, task_id="work-author", run_nonce="a", status="done", repo="pub",
                     ticket=ticket, pr=pr)
    for index, (head, verdict) in enumerate(zip(heads, ("CHANGES_REQUESTED", "APPROVED"), strict=True), start=1):
        review_at = at + timedelta(minutes=index)
        fixtures._append(batch_state, emit_mod.review_round_event(
            {"task_id": f"work-review-{index}", "run_nonce": "r", "repo": "pub"},
            pr=pr, reviewed_sha=head, review_round=index, verdict=verdict, now=review_at, repos=fixtures.REPOS,
        ), review_at)
    ci_at = at + timedelta(minutes=3)
    fixtures._ci(batch_state, ci_at, repo="pub", pr=pr, head=heads[-1], run_id=9550, conclusion="success")
    group_at = at + timedelta(minutes=4)
    run, jobs = fixtures._run(9551, 1, fixtures.SHA["fix"], "success")
    fixtures._append(batch_state, emit_mod.merge_group_event(
        repo="pub", visibility="public", run=run, jobs=jobs, jobs_attempt=1,
        receipt={"tested_sha": run["head_sha"], "entries": [{"pr": pr, "head_sha": heads[-1]}]},
        now=group_at, repos=fixtures.REPOS,
    ), group_at)
    merged_at = at + timedelta(minutes=5)
    fixtures._append(batch_state, emit_mod.pr_landed_event(
        repo="pub", visibility="public", pr=pr, head_sha=heads[-1],
        merged_at=merged_at.isoformat(), timeline=[], attempts=[], now=merged_at,
    ), merged_at)

    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=fixtures.REPOS)
    results = (
        query.trace(read, "work-author")["result"],
        query.work_item(read, ticket=ticket)["result"],
        query.work_item(read, repo="pub", pr=pr)["result"],
    )
    for result in results:
        assert result["ticket"] == ticket
        assert result["prs"] == [{"repo": "pub", "number": pr}]
        assert [event["event_type"] for event in result["timeline"]] == [
            "task.settled", "review.round", "review.round", "ci.result", "merge_group.result", "pr.landed",
        ]
        assert [event["review_round"] for event in result["timeline"] if event["stage"] == "review"] == [1, 2]
        assert result["stages"]["landing"] == "ok"
    settings = query.QuerySettings(max_items=4)
    newest = query.work_item(read, ticket=ticket, settings=settings)["result"]
    older = query.work_item(read, ticket=ticket, offset=newest["next_offset"], settings=settings)["result"]
    assert newest["timeline_total"] == 6 and older["next_offset"] is None
    assert older["timeline"] + newest["timeline"] == results[0]["timeline"]


def test_paging_pinned_window_returns_each_task_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: truncation or a re-emitted settlement between pages hides or duplicates tasks."""
    from lu_machinery.api.telemetry_router import _tasks_summary

    batch_state = tmp_path
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    at = NOW - timedelta(minutes=2)
    task_ids = [f"page-task-{index:03d}" for index in range(203)]
    for task_id in task_ids:
        fixtures._settle(batch_state, at, task_id=task_id, run_nonce="first", status="done", repo="pub")

    def read():
        return query.open_read(batch_state, query.PUBLIC_CALLER, repos=fixtures.REPOS)

    page = _tasks_summary(read(), hours=1)["result"]
    assert page["total_tasks"] == 203
    assert page["tasks_truncated"] is True and page["next_offset"] == 200
    after = NOW + timedelta(minutes=1)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: after)
    fixtures._settle(batch_state, after, task_id=task_ids[-1], run_nonce="first", status="done", repo="pub")
    fixtures._settle(batch_state, after, task_id="new-task", run_nonce="first", status="done", repo="pub")
    next_page = _tasks_summary(read(), hours=1, until=page["page_until"],
                               offset=page["next_offset"])["result"]
    assert next_page["total_tasks"] == 203 and next_page["next_offset"] is None
    assert [row["task_id"] for row in page["tasks"] + next_page["tasks"]] == task_ids


def test_public_work_health_isolates_private_attempts_and_never_guesses_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: private attempts or private recovery events leak into public work health,
    or a CI pass on a different head SHA falsely marks an unmerged earlier head as recovered."""
    bs = tmp_path / "batch_state"
    bs.mkdir()
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(query, "_now", lambda: NOW)
    t0 = NOW - timedelta(hours=2)

    # Public failed run + private done run with the SAME task_id: public caller must NOT see private recovery!
    fixtures._settle(
        bs, t0, task_id="shared-id", run_nonce="pub1" * 8, repo="pub", status="failed",
        finished_at=t0.isoformat(),
    )
    fixtures._settle(
        bs, t0 + timedelta(minutes=10), task_id="shared-id", run_nonce="priv1" * 8, repo="priv", status="done",
        finished_at=(t0 + timedelta(minutes=10)).isoformat(),
    )
    # Public CI failure on head A, followed by CI pass on DIFFERENT head B (no merge): must NOT guess same-head recovery.
    head_a, head_b = "1" * 40, "2" * 40
    fixtures._ci(bs, t0 + timedelta(minutes=20), repo="pub", pr=301, head=head_a, run_id=3011, attempt=1, conclusion="failure")
    fixtures._ci(bs, t0 + timedelta(minutes=30), repo="pub", pr=301, head=head_b, run_id=3012, attempt=1, conclusion="success")

    pub_res = query.errors(query.open_read(bs, query.PUBLIC_CALLER, repos=fixtures.REPOS), hours=24)["result"]
    assert pub_res["accounting"]["by_bucket"]["failed_work"] == 2
    assert pub_res["accounting"]["by_bucket"]["recovered"] == 0
    assert pub_res["work_health"]["failed_work_total"] == 2
    assert pub_res["work_health"]["recovered_work_total"] == 0
    assert pub_res["accounting"]["unaccounted"] == 0
