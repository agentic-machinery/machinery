"""The opened-to-merged split counts every minute once and never reports a partial sample."""
from __future__ import annotations

from typing import Any

import pytest

from lu_machinery.telemetry import landing_time

A, B = "a" * 40, "b" * 40


def at(minute: int) -> str:
    return f"2026-12-24T{10 + minute // 60:02d}:{minute % 60:02d}:00Z"


def commit(oid: str, pushed: int, tested: int, *, green: bool = True, status: tuple[int, str] | None = None) -> dict[str, Any]:
    return {"commit": {
        "oid": oid,
        "status": status and {"contexts": [
            {"context": "fleet/cross-family-review", "state": status[1], "createdAt": at(status[0])}]},
        "checkSuites": {"nodes": [
            {"createdAt": at(pushed), "workflowRun": {"event": "pull_request"}, "checkRuns": {"nodes": [
                {"conclusion": "SUCCESS" if green else "FAILURE", "completedAt": at(tested)}]}},
            {"createdAt": at(pushed), "workflowRun": None, "checkRuns": {"nodes": []}},
        ]},
    }}


def verdict(minute: int, oid: str, word: str) -> dict[str, str]:
    return {"createdAt": at(minute), "body": f"### Cross-family review\n\nhead: {oid}\nReviewer family: x\nVERDICT: {word}\n"}


def merged(minute: int, commits: list[dict[str, Any]], comments: list[dict[str, str]], queue: list[tuple[int, str | None]]) -> dict[str, Any]:
    events = [{"__typename": "AddedToMergeQueueEvent", "createdAt": at(when)} if reason is None
              else {"__typename": "RemovedFromMergeQueueEvent", "createdAt": at(when), "reason": reason}
              for when, reason in queue]
    return {"number": 1, "createdAt": at(0), "mergedAt": at(minute), "commits": {"nodes": commits},
            "comments": {"nodes": comments}, "timelineItems": {"nodes": events}}


def test_every_minute_goes_to_exactly_one_wait() -> None:
    """Defect class: a minute counted twice, or in no wait, hides the largest wait."""
    row = merged(
        100,
        [commit(A, 1, 6), commit(B, 30, 50)],
        [verdict(20, A, "CHANGES_REQUESTED"), verdict(42, B, "APPROVED"), {"createdAt": at(43), "body": "VERDICT: none"}],
        [(55, None), (70, "failed_checks"), (80, None), (100, "merged")],
    )
    # waiting 0-1, review 1-20, repair 20-30, review 30-42, tests 42-50, waiting 50-55, queue 55-70, repair 70-80, queue
    assert landing_time.split(row) == {"queue": 35.0, "review": 31.0, "tests": 8.0, "repair": 20.0, "waiting": 6.0}


@pytest.mark.parametrize(("status", "expected"), [
    ((15, "SUCCESS"), {"queue": 10.0, "review": 15.0, "tests": 0.0, "repair": 0.0, "waiting": 5.0}),
    ((15, "PENDING"), {"queue": 10.0, "review": 0.0, "tests": 5.0, "repair": 0.0, "waiting": 15.0}),
])
def test_a_verdict_known_only_from_the_commit_status_still_ends_the_review(
    status: tuple[int, str], expected: dict[str, float],
) -> None:
    """Defect class: a missing verdict comment, or a pending status, is read as a finished or endless review."""
    assert landing_time.split(merged(30, [commit(A, 0, 5, status=status)], [], [(20, None), (30, "merged")])) == expected


def test_red_checks_without_a_verdict_are_repair() -> None:
    """Defect class: time spent on a red pull request is reported as idle waiting."""
    row = merged(40, [commit(A, 0, 10, green=False), commit(B, 25, 30)], [verdict(30, B, "APPROVE")], [(30, None)])
    assert landing_time.split(row) == {"queue": 10.0, "review": 5.0, "tests": 10.0, "repair": 15.0, "waiting": 0.0}


def test_report_gives_the_median_and_the_shares_of_typical_changes() -> None:
    """Defect class: one very slow change decides which wait looks largest for the typical change."""
    quick = [merged(20, [commit(A, 0, 5)], [verdict(10, A, "APPROVE")], [(10, None), (20, "merged")]) for _ in range(9)]
    stuck = merged(600, [commit(A, 0, 5)], [verdict(10, A, "APPROVE")], [(590, None), (600, "merged")])
    result = landing_time.report([*quick, stuck])
    assert (result["merged"], result["median_minutes"], result["p90_minutes"]) == (10, 20.0, 20.0)
    assert result["waits"]["waiting"] == {"share_percent": 74.4, "middle_share_percent": 0.0, "median_minutes": 0.0}
    assert result["waits"]["queue"]["middle_share_percent"] == 50.0


def test_an_unreadable_pull_request_fails_instead_of_shrinking_the_sample(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: GitHub refuses one change and the median silently covers fewer."""
    def answer(text: str) -> dict[str, Any] | None:
        if text.startswith("{search"):
            return {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                               "nodes": [{"number": n, "mergedAt": at(n)} for n in (1, 2, 3)]}}
        if "p2:" in text:
            return None
        return {"repository": {f"p{n}": merged(20, [], [], []) | {"number": n} for n in (1, 3) if f"p{n}:" in text}}

    monkeypatch.setattr(landing_time, "_query", answer)
    with pytest.raises(SystemExit) as stopped:
        landing_time.main(["--repo", "unit/public"])
    assert stopped.value.code == 1
    assert "pull request 2 could not be read" in capsys.readouterr().err
    assert [row["number"] for row in landing_time.read("unit/public", 1)] == [3]
