"""Offline fixtures for the four-repository CI signal. No GitHub writes or model calls."""

from datetime import UTC, datetime, timedelta

from lu_machinery.signals.detectors import green_checks as checks
from lu_machinery.signals.types import ReadingStatus

NOW = datetime(2026, 12, 27, tzinfo=UTC)
HEAD = "a" * 40


def commit(state, head=HEAD):
    return {"oid": head, "statusCheckRollup": {"state": state}}


def pull(number, state):
    return {"number": number, "headRefOid": HEAD, "headRefName": "fix/something", "isCrossRepository": False,
            "commits": {"nodes": [{"commit": commit(state)}]}}


def page(main="SUCCESS", pulls=(), after=None):
    return {"nameWithOwner": "org/test", "ref": {"target": commit(main)},
            "pullRequests": {"nodes": list(pulls), "pageInfo": {"hasNextPage": bool(after), "endCursor": after}}}


def run(number, conclusion, workflow=1):
    return {"id": number, "workflow_id": workflow, "head_branch": "main", "head_sha": "b" * 40,
            "event": "schedule", "status": "completed", "conclusion": conclusion, "run_attempt": 1}


def test_paginated_draft_pr_failure_is_not_lost_behind_a_pending_main():
    pages = iter([page("PENDING", [pull(1, "SUCCESS")], "more"),
                  page("PENDING", [dict(pull(2, "ERROR"), isDraft=True)])])
    readings = checks.heads("machinery", "org/test", lambda query: {"repository": next(pages)})
    assert {r.subject: r.status for r in readings} == {
        "main:machinery": ReadingStatus.UNKNOWN,
        "pr:machinery:1": ReadingStatus.CLEAR,
        "pr:machinery:2": ReadingStatus.BREACHED,
    }


def test_wrong_commit_cannot_launch_a_repair_or_erase_an_existing_failure():
    moved = dict(pull(3, "FAILURE"), headRefOid="c" * 40)
    readings = checks.heads("machinery", "org/test", lambda query: {"repository": page("FAILURE", [moved])})
    assert [(r.status, r.evidence_ref) for r in readings] == [
        (ReadingStatus.BREACHED, HEAD), (ReadingStatus.UNKNOWN, None)]


def test_newer_nightly_supersedes_only_its_own_workflow_and_pending_is_not_green():
    runs = [run(9, "success"), run(8, "failure"), run(7, "failure", 2),
            dict(run(6, None, 3), status="queued"), run(5, "failure", 3)]
    readings = checks.workflows("public", "nightly", runs)
    assert {r.subject: r.status for r in readings} == {
        "nightly:public:1": ReadingStatus.CLEAR, "nightly:public:2": ReadingStatus.BREACHED,
        "nightly:public:3": ReadingStatus.UNKNOWN,
    }


def test_unreadable_inventory_retains_open_cases_without_hiding_other_repositories():
    def collect(repo):
        if repo == "public":
            raise TimeoutError
        return checks.heads(repo, "org/test", lambda query: {"repository": page("FAILURE")})

    result = checks.scan(NOW + timedelta(minutes=5), collect, ["pr:public:7", "pr:machinery:2"])
    found = {r.subject: r.status for r in result}
    assert found["pr:public:7"] == ReadingStatus.UNKNOWN
    assert "pr:machinery:2" not in found  # complete list, PR closed
    assert {key for key, state in found.items() if state == ReadingStatus.BREACHED} == {
        "main:machinery", "main:infra-private", "main:kube-dojo"}


def incident(subject, start=NOW, end=None, owner="worker"):
    from lu_machinery.signals.types import CaseState
    return CaseState(subject, "SIG-123456789012", "green-checks", subject, "occ-1",
                     "resolved" if end else "open", start, "resolved" if end else "acted", end or start, owner)


def test_weekly_clips_open_and_carry_in_main_time_and_excludes_pr_and_future():
    from lu_machinery.ops.green_checks import Diagnosis, weekly
    start = NOW - timedelta(days=7)
    cases = [incident("main:public", start - timedelta(days=1), start + timedelta(seconds=50)),
             incident("main:machinery", NOW - timedelta(seconds=70)), incident("main:future"),
             incident("pr:public:1", start)]
    line = weekly(cases, NOW, lambda c: Diagnosis("cache"))
    assert "2 times" in line and "120 repository-seconds" in line and "cache" in line and "\n" not in line


def test_private_page_keeps_closed_repeats_off_open_list_and_escapes_owner():
    from lu_machinery.ops.green_checks import Diagnosis, page
    cases = [incident("main:public", NOW - timedelta(days=2), NOW - timedelta(days=1)),
             incident("pr:machinery:7", owner="<script>")]
    html = page(cases, NOW, lambda c: Diagnosis("missing-wheel"))
    assert "missing-wheel (2)" in html and "main:public" not in html
    assert "pr:machinery:7" in html and "&lt;script&gt;" in html and "<script>" not in html


def test_unrelated_or_duplicated_report_cannot_request_owner_action(tmp_path, monkeypatch):
    from lu_machinery.ops import green_checks as report

    monkeypatch.setattr(report, "batch_state_dir", lambda: tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "worker.json").write_text("{}")
    result = tasks / "worker.result"
    case = incident("main:public")
    for action in ("login", "money", "loss", "content"):
        line = f"CI report {case.case_ref} unavailable {action}\n"
        result.write_text(line)
        assert report.diagnosis(case).need == action
    for invalid in (line + line, line.replace(case.case_ref, "SIG-123456789013"), line.replace("content", "review")):
        result.write_text(invalid)
        assert report.diagnosis(case).need == "none"


def test_unassigned_incident_does_not_name_the_default_lane_as_a_repair_worker():
    from lu_machinery.ops.green_checks import Diagnosis, page
    html = page([incident("main:public", owner="cto")], NOW, lambda c: Diagnosis())
    assert "waiting" in html and ">cto<" not in html


def test_late_workflow_coverage_does_not_extend_resolved_main_downtime(monkeypatch, capsys):
    from contextlib import nullcontext

    from lu_machinery.ops import green_checks as report

    now = datetime.now(UTC)
    end = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    rows = [dict(case_id="id", case_ref="SIG-A12345678901", occurrence_id="occ", signal_id=report.SIGNAL,
                 subject="main:public", event=event, reason_code=reason, occurred_at=end - timedelta(minutes=ago))
            for ago, event, reason in [(25, "observed", "check_failed"), (10, "resolved", "verified_clear"),
                                       (5, "verified", "workflow_covered")]]
    monkeypatch.setattr(report.ledger, "connect_ledger", lambda: nullcontext(None))
    monkeypatch.setattr(report.ledger, "fetch_action_rows", lambda conn, signal_id: rows)
    assert report.main(["--weekly"]) == 0
    assert "900 repository-seconds" in capsys.readouterr().out
