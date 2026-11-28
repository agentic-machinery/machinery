"""The five held-out workflow decisions of plan Slice 4, answered by ``telemetry.query`` (TRACETEL-1128).

Each test names the wrong decision it catches. The fixtures live in ``heldout_fixtures.py``; the independent
agent run recorded in the PR body used the same builder and only the CLI.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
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
    assert result["stages"] == {"run": "ok", "review": "ok", "ci": "failed"}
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
        "constraint": "admission_capacity"}
    assert query.capacity(_read(built), task_id=second)["result"]["latest"] == "unknown"
