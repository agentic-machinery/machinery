"""The opened-to-merged split counts every minute once and never reports a partial sample."""
from __future__ import annotations

from typing import Any

import pytest

from lu_machinery.common.github_client import Result
from lu_machinery.review.record_cf_verdict import build_comment
from lu_machinery.telemetry import landing_time

A, B = "a" * 40, "b" * 40
REPO = "unit/public"


def at(minute: int) -> str:
    return f"2026-12-24T{10 + minute // 60:02d}:{minute % 60:02d}:00Z"


def commit(oid: str, pushed: int, tested: int, *, green: bool = True) -> dict[str, Any]:
    return {"commit": {
        "oid": oid,
        "checkSuites": {"nodes": [
            {"createdAt": at(pushed), "workflowRun": {"event": "pull_request"}, "checkRuns": {"nodes": [
                {"conclusion": "SUCCESS" if green else "FAILURE", "completedAt": at(tested)}]}},
            {"createdAt": at(pushed), "workflowRun": None, "checkRuns": {"nodes": []}},
        ], "pageInfo": {"hasNextPage": False}},
    }}


def verdict(minute: int, oid: str, word: str) -> dict[str, str]:
    body = build_comment(sha=oid, task_id="review", started="2026-12-24T10:00:00.000000+00:00", verdict=word, model="gpt-6.2-sol", family="openai",
                         reply=f"VERDICT: {word}")
    return {"created_at": at(minute), "body": body}


def merged(minute: int, commits: list[dict[str, Any]], comments: list[dict[str, str]], queue: list[tuple[int, str | None]]) -> dict[str, Any]:
    events = [{"__typename": "AddedToMergeQueueEvent", "createdAt": at(when)} if reason is None
              else {"__typename": "RemovedFromMergeQueueEvent", "createdAt": at(when), "reason": reason}
              for when, reason in queue]
    return {"number": 1, "createdAt": at(0), "mergedAt": at(minute), "commits": {"nodes": commits, "pageInfo": {"hasPreviousPage": False, "startCursor": None}},
            "comments": {"nodes": comments, "pageInfo": {"hasNextPage": False}},
            "timelineItems": {"nodes": events, "pageInfo": {"hasNextPage": False}}}


def test_every_minute_goes_to_exactly_one_wait() -> None:
    """Defect class: a minute counted twice, or in no wait, hides the largest wait."""
    row = merged(
        100,
        [commit(A, 1, 6), commit(B, 30, 50)],
        [verdict(20, A, "CHANGES_REQUESTED"), verdict(42, B, "APPROVED"), {"created_at": at(43), "body": f"head: {B}\nVERDICT: CHANGES_REQUESTED"}],
        [(55, None), (70, "failed_checks"), (80, None), (100, "merged")],
    )
    # waiting 0-1, review 1-20, repair 20-30, review 30-42, tests 42-50, waiting 50-55, queue 55-70, repair 70-80, queue
    assert landing_time.split(REPO, row) == {"queue": 35.0, "review": 31.0, "tests": 8.0, "repair": 20.0, "waiting": 6.0}


def test_red_checks_without_a_verdict_are_repair() -> None:
    """Defect class: time spent on a red pull request is reported as idle waiting."""
    row = merged(40, [commit(A, 0, 10, green=False), commit(B, 25, 30)], [verdict(30, B, "APPROVED")], [(30, None)])
    assert landing_time.split(REPO, row) == {"queue": 10.0, "review": 5.0, "tests": 10.0, "repair": 15.0, "waiting": 0.0}


def test_red_checks_are_repair_even_while_a_review_is_still_running() -> None:
    """Defect class: minutes after a failed CI Gate count as review because its verdict comes later."""
    row = merged(60, [commit(A, 0, 10, green=False), commit(B, 40, 45)],
                 [verdict(30, A, "CHANGES_REQUESTED"), verdict(50, B, "APPROVED")], [(50, None), (60, "merged")])
    assert landing_time.split(REPO, row) == {"queue": 10.0, "review": 20.0, "tests": 0.0, "repair": 30.0, "waiting": 0.0}


def test_report_gives_the_median_and_the_shares_of_typical_changes() -> None:
    """Defect class: one very slow change decides which wait looks largest for the typical change."""
    quick = [merged(20, [commit(A, 0, 5)], [verdict(10, A, "APPROVED")], [(10, None), (20, "merged")]) for _ in range(9)]
    stuck = merged(600, [commit(A, 0, 5)], [verdict(10, A, "APPROVED")], [(590, None), (600, "merged")])
    result = landing_time.report(REPO, [*quick, stuck])
    assert (result["merged"], result["median_minutes"], result["p90_minutes"]) == (10, 20.0, 20.0)
    assert result["waits"]["waiting"] == {"share_percent": 74.4, "middle_share_percent": 0.0, "median_minutes": 0.0}
    assert result["waits"]["queue"]["middle_share_percent"] == 50.0


def github(
    monkeypatch: pytest.MonkeyPatch, rows: dict[int, dict[str, Any] | None], *, updated: dict[int, int] | None = None,
    size: int = 100, total: int | None = None, earlier: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Answer the command's queries as GitHub does and return them; a ``None`` row is a change it cannot return.

    *updated* moves a change in the update order, *size* is the page size, *total* the reported number of merges and
    *earlier* the older commits of change 1, which only a second query returns.
    """
    asked: list[str] = []
    moved = {number: at((updated or {}).get(number, number)) for number in rows}
    order = sorted(rows, key=lambda number: moved[number], reverse=True)

    def answer(text: str) -> dict[str, Any] | None:
        asked.append(text)
        if text.startswith("{search"):
            start = 0 if "after:null" in text else int(text.split('after:"')[1].split('"')[0])
            page = order[start: start + size]
            return {"search": {"issueCount": total or len(rows), "pageInfo": {
                "hasNextPage": start + size < len(order), "endCursor": str(start + size)},
                "nodes": [{"number": n, "mergedAt": at(n), "updatedAt": moved[n]} for n in page]}}
        if "before:" in text:
            return {"repository": {"p": {"commits": {
                "nodes": earlier, "pageInfo": {"hasPreviousPage": False, "startCursor": None}}}}}
        found = {f"p{number}": row and row | {"number": number} for number, row in rows.items() if f"p{number}:" in text}
        return None if None in found.values() else {"repository": found}

    monkeypatch.setattr(landing_time, "_query", answer)
    return asked


CHECKED = merged(20, [commit(A, 0, 5)], [], [])


def test_an_unreadable_pull_request_fails_instead_of_shrinking_the_sample(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: GitHub refuses one change and the median silently covers fewer."""
    github(monkeypatch, {1: CHECKED, 2: None, 3: CHECKED})
    with pytest.raises(SystemExit) as stopped:
        landing_time.main(["--repo", REPO])
    assert stopped.value.code == 1
    assert "pull request 2 could not be read" in capsys.readouterr().err
    assert [row["number"] for row in landing_time.read(REPO, 1)] == [3]


def test_a_sample_without_any_ci_run_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: GitHub returns no check runs and every minute is reported as waiting."""
    github(monkeypatch, {1: merged(20, [], [], [])})
    with pytest.raises(landing_time.ReadFailed, match="CI Gate"):
        landing_time.read(REPO, 1)


def test_older_changes_with_new_comments_do_not_push_out_the_latest_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the list is sorted by update, so old changes updated today fill the first pages."""
    github(monkeypatch, dict.fromkeys(range(1, 9), CHECKED), updated=dict.fromkeys(range(1, 7), 50), size=2)
    assert [row["number"] for row in landing_time.read(REPO, 2)] == [8, 7]


def test_a_list_that_ends_before_the_proof_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: GitHub ends a search at 1,000 results and the command takes them for all."""
    github(monkeypatch, dict.fromkeys(range(1, 5), CHECKED), total=2000)
    with pytest.raises(landing_time.ReadFailed, match="does not prove"):
        landing_time.read(REPO, 5)


def test_commits_beyond_the_first_answer_are_read_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the first pushes of a long change are cut off and their minutes counted as waiting."""
    cut = merged(20, [commit(B, 10, 12)], [], [(15, None)])
    cut["commits"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "old"}
    github(monkeypatch, {1: cut}, earlier=[commit(A, 0, 5, green=False)])
    assert landing_time.split(REPO, landing_time.read(REPO, 1)[0]) == {
        "queue": 5.0, "review": 0.0, "tests": 7.0, "repair": 5.0, "waiting": 3.0}


@pytest.mark.parametrize("part", ["comments", "timelineItems"])
def test_a_history_that_does_not_fit_is_an_error(monkeypatch: pytest.MonkeyPatch, part: str) -> None:
    """Defect class: a cut-off list of verdicts or queue events gives a wrong split without a word."""
    github(monkeypatch, {1: CHECKED | {part: {"nodes": [], "pageInfo": {"hasNextPage": True}}}})
    with pytest.raises(landing_time.ReadFailed, match="does not fit"):
        landing_time.read(REPO, 1)


def test_a_github_limit_stops_the_run_at_the_first_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a limited run asks again for each change and holds GitHub for every other caller of the host."""
    listing = {"data": {"search": {"issueCount": 8, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
        {"number": n, "mergedAt": at(n), "updatedAt": at(n)} for n in range(1, 9)]}}}
    answers = [Result(value=listing)]
    asked: list[str] = []

    class Limited:
        def request(self, method: str, endpoint: str, **_: Any) -> Result:
            asked.append(f"{method} {endpoint}")
            return answers.pop() if answers else Result(error="github_rate_limited")

    monkeypatch.setattr(landing_time, "GitHubClient", Limited)
    with pytest.raises(SystemExit):
        landing_time.main(["--repo", REPO])
    assert asked == ["POST graphql"] * 2
    assert "limit is reached" in capsys.readouterr().err
