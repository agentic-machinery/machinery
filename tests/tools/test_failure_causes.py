"""Behavior and contract tests for lu_machinery.tools.failure_causes (#3494)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.tools import failure_causes


def _write_record(directory: Path, task_id: str, **fields: Any) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "schema_version": 2,
        "task_id": task_id,
        "agent": "claude",
        "mode": "workspace-write",
        "status": "done",
        "started_at": "2026-12-23T10:00:00+00:00",
        "finished_at": "2026-12-23T10:05:00+00:00",
    }
    record.update(fields)
    path = directory / f"{task_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_counts_each_recurring_cause_without_double_counting_and_includes_archive(tmp_path: Path) -> None:
    """Fails if tasks are double-counted across buckets, archive records are dropped, or active tasks are counted."""
    archive = tmp_path / "archive"
    _write_record(tmp_path, "t-done", status="done", finished_at="2026-12-23T01:00:00+00:00")
    _write_record(tmp_path, "t-running", status="running", finished_at=None, started_at="2026-12-23T02:00:00+00:00")
    _write_record(
        archive,
        "t-cap",
        status="failed",
        never_started_reason="admission_capacity",
        error="admission_capacity: placement_server_ineligible: host-peer: quarantined",
        finished_at="2026-12-23T03:00:00+00:00",
    )
    _write_record(
        archive,
        "t-report",
        status="failed",
        error="changes_report_missing_or_invalid",
        finished_at="2026-12-23T04:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-rev-ci",
        status="failed",
        never_started_reason="review_setup_refusal",
        error="review_setup_refusal: REVIEW_REQUIRED_CHECK_FAILED: repo#1 head abc has failed required checks: Ruff",
        pr=1,
        finished_at="2026-12-24T05:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-rev-adv",
        status="failed",
        never_started_reason="review_setup_refusal",
        error="review_setup_refusal: review independence: reviewer family openai is not outside the branch's author families ['anthropic', 'openai']",
        pr=None,
        finished_at="2026-12-24T06:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-rev-gh",
        status="failed",
        never_started_reason="review_setup_refusal",
        error='review_setup_refusal: review admission: {"error": "github_rate_limited"}',
        pr=2,
        finished_at="2026-12-24T06:30:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-pl-missing",
        status="no_deliverable",
        error="placement_commits_missing",
        finished_at="2026-12-24T07:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-pl-pub",
        status="failed",
        error="placement_landing_refused:publication_unverifiable",
        delivery_merge_sha="a" * 40,
        finished_at="2026-12-24T08:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-pr-scope",
        status="no_deliverable",
        error="no_commits_or_unknown",
        pr_scope=["14532", "14533"],
        finished_at="2026-12-24T09:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-crash-settle",
        status="crashed",
        error="supervisor exited without a result",
        settling_at="2026-12-24T10:00:00+00:00",
        finished_at="2026-12-24T10:30:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-crash-unnamed",
        status="crashed",
        error=None,
        finished_at="2026-12-24T11:00:00+00:00",
    )

    report = failure_causes.count_failure_causes(
        start_date="2026-12-23",
        end_date="2026-12-24",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 25, 2, 0, tzinfo=UTC),
    )

    by_key = {row["key"]: row for row in report["rows"]}
    assert report["days"] == ["2026-12-23", "2026-12-24"]
    # Running task excluded; all 11 terminal records counted (3 on Dec 23, 8 on Dec 24).
    assert report["all_ended"]["counts"] == {"2026-12-23": 3, "2026-12-24": 8}
    # admission_capacity with placement text counts ONLY in start_refused_no_room.
    assert by_key["start_refused_no_room"]["counts"] == {"2026-12-23": 1, "2026-12-24": 0}
    assert by_key["report_form_wrong"]["counts"] == {"2026-12-23": 1, "2026-12-24": 0}
    assert by_key["review_refused"]["counts"] == {"2026-12-23": 0, "2026-12-24": 3}
    # placement_commits_missing counts ONLY in placement_transfer_lost, NOT nothing_pushed.
    assert by_key["placement_transfer_lost"]["counts"] == {"2026-12-23": 0, "2026-12-24": 2}
    assert by_key["nothing_pushed"]["counts"] == {"2026-12-23": 0, "2026-12-24": 1}
    assert by_key["crashed"]["counts"] == {"2026-12-23": 0, "2026-12-24": 2}
    # False-failure tracker captures report_form_wrong, failed+delivery_merge_sha, and pr_scope no_deliverable.
    assert report["work_done_recorded_failed"]["counts"] == {"2026-12-23": 1, "2026-12-24": 2}

    rev_reasons = {item["reason"]: item for item in report["reasons"]["review_refused"]}
    assert rev_reasons["review_required_check_failed"]["preventable"] is True
    assert rev_reasons["same_family_branch_advisory"]["preventable"] is True
    assert rev_reasons["github_transient"]["preventable"] is False

    crash_reasons = {item["reason"]: item for item in report["reasons"]["crashed"]}
    assert crash_reasons["supervisor_exited_during_settlement"]["named_cause"] is True
    assert crash_reasons["unnamed_crash"]["named_cause"] is False


def test_fails_closed_on_corrupt_task_record_and_creates_no_files(tmp_path: Path) -> None:
    """Fails if corrupt task JSON is silently skipped or if counting creates files in the task store."""
    _write_record(tmp_path, "t-good", finished_at="2026-12-24T01:00:00+00:00")
    before = sorted(p.name for p in tmp_path.iterdir())

    report = failure_causes.count_failure_causes(
        start_date="2026-12-24", end_date="2026-12-24", tasks_root=tmp_path,
    )
    assert report["all_ended"]["total"] == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == before

    (tmp_path / "t-broken.json").write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable task record"):
        failure_causes.count_failure_causes(
            start_date="2026-12-24", end_date="2026-12-24", tasks_root=tmp_path,
        )


def test_synthetic_future_date_range_does_not_skip_fresh_records(tmp_path: Path) -> None:
    """Fails if the mtime/ctime cutoff skips newly written records when querying a future UTC range."""
    _write_record(
        tmp_path,
        "t-future",
        status="crashed",
        returncode_reason="dispatch_died_after_admission",
        error=None,
        finished_at="2099-01-05T12:00:00+00:00",
    )
    report = failure_causes.count_failure_causes(
        start_date="2099-01-05",
        end_date="2099-01-05",
        tasks_root=tmp_path,
        now=datetime(2099, 1, 5, 18, 0, tzinfo=UTC),
    )
    by_key = {row["key"]: row for row in report["rows"]}
    assert by_key["crashed"]["total"] == 1
    assert report["reasons"]["crashed"][0]["reason"] == "dispatch_died_after_admission"
    assert report["reasons"]["crashed"][0]["named_cause"] is True


def test_skips_old_archived_records_outside_window_and_rejects_inverted_range(tmp_path: Path) -> None:
    """Fails if inverted date ranges succeed or if records outside the window leak into totals."""
    archive = tmp_path / "archive"
    old_path = _write_record(archive, "t-old", status="crashed", finished_at="2026-12-10T10:00:00+00:00")
    old_ts = datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp()
    os.utime(old_path, (old_ts, old_ts))
    _write_record(tmp_path, "t-in", status="done", finished_at="2026-12-24T10:00:00+00:00")

    report = failure_causes.count_failure_causes(
        start_date="2026-12-23",
        end_date="2026-12-24",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    assert report["all_ended"]["total"] == 1
    assert all(row["total"] == 0 for row in report["rows"])

    with pytest.raises(ValueError, match="after end date"):
        failure_causes.count_failure_causes(start_date="2026-12-25", end_date="2026-12-24", tasks_root=tmp_path)


def test_cli_json_and_markdown_modes_and_nonzero_on_error(tmp_path: Path, capsys) -> None:
    """Fails if the CLI exits 0 on invalid dates or emits JSON that disagrees with count_failure_causes."""
    _write_record(
        tmp_path,
        "t-rev",
        status="failed",
        never_started_reason="review_setup_refusal",
        error="review_setup_refusal: review dispatch refused: REVIEW_OUTCOME_REQUIRED: rv1 (abc): verdict",
        pr=42,
        finished_at="2026-12-24T12:00:00+00:00",
    )

    rc = failure_causes.main([
        "--tasks-dir", str(tmp_path), "--from", "2026-12-24", "--to", "2026-12-24", "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "failure-causes.v1"
    assert payload["reasons"]["review_refused"][0]["reason"] == "review_outcome_required_verdict"

    rc_md = failure_causes.main([
        "--tasks-dir", str(tmp_path), "--from", "2026-12-24", "--to", "2026-12-24", "--breakdown",
    ])
    assert rc_md == 0
    out_md = capsys.readouterr().out
    assert "| Review refused before it starts | 1 | 1 |" in out_md
    assert "| review_outcome_required_verdict | 1 | 1 |" in out_md

    rc_bad = failure_causes.main([
        "--tasks-dir", str(tmp_path), "--from", "2026-12-25", "--to", "2026-12-24",
    ])
    assert rc_bad == 1
    assert "error:" in capsys.readouterr().err


def test_failure_cause_returns_key_and_label_for_monitor_reuse() -> None:
    """Fails if per-record failure_cause() disagrees with CAUSE_ROWS labels, crashes on non-string status, or classifies done/active records."""
    assert failure_causes.failure_cause({"status": ["failed"], "error": "placement_unreachable"}) == (None, None)
    assert failure_causes.failure_cause({"status": "done", "error": "placement_unreachable"}) == (None, None)
    assert failure_causes.failure_cause({"status": "running", "error": "placement_unreachable"}) == (None, None)
    assert failure_causes.failure_cause({
        "status": "failed",
        "never_started_reason": "review_setup_refusal",
        "error": "review_setup_refusal: REVIEW_REQUIRED_CHECK_FAILED: x",
    }) == ("review_refused", "Review refused before it starts")
    assert failure_causes.failure_cause({
        "status": "failed",
        "error": "claude: exited with status 2: strict mode?hands_serve: placement_artifacts_invalid",
    }) == ("placement_transfer_lost", "Result not taken over from another server")
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "error": "claude: exited with status 2: strict mode?hands_serve: placement_artifacts_invalid",
    }) == ("placement_transfer_lost", "import_artifacts_invalid")
    assert failure_causes.failure_cause({
        "status": "crashed",
        "returncode_reason": "dispatch_died_after_admission",
    }) == ("crashed", "Crashed")


def test_placement_terminal_codes_count_as_transfer_lost_even_on_crashed_or_bare_errors() -> None:
    """Defect class (#3501 F1): terminal placement_* codes drop out of placement_transfer_lost or land in crashed."""
    assert failure_causes.classify_failure_cause({
        "status": "crashed",
        "error": "placement_landing_unknown",
    }) == ("placement_transfer_lost", "landing_unknown")
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "error": "placement_stop_refused",
    }) == ("placement_transfer_lost", "placement_stop_refused")
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "error": "placement_artifacts_invalid",
    }) == ("placement_transfer_lost", "import_artifacts_invalid")
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "error": "placement_publish_refused:head_moved",
    }) == ("placement_transfer_lost", "publish_refused")
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "error": "orphaned_child_tasks: child-1; placement_landing_refused:publication_unverifiable",
    }) == ("placement_transfer_lost", "landing_publication_unverifiable")
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "never_started_reason": "route_eligibility",
        "error": "placement_route_refused",
    }) == (None, None)


def test_read_only_missing_final_message_and_orchestrator_blocked_are_excluded_from_nothing_pushed() -> None:
    """Defect class (#3501 F2): read-only or orchestrator no_deliverable runs inflate nothing_pushed."""
    assert failure_causes.classify_failure_cause({
        "status": "no_deliverable",
        "mode": "read-only",
        "no_deliverable_reason": "missing_final_message",
        "error": "codex: missing completion or final text",
    }) == (None, None)
    assert failure_causes.classify_failure_cause({
        "status": "no_deliverable",
        "mode": "workspace-write",
        "no_deliverable_reason": "missing_final_message:empty",
        "error": "agy: missing final text",
    }) == (None, None)
    assert failure_causes.classify_failure_cause({
        "status": "no_deliverable",
        "mode": "workspace-write",
        "error": "orchestrator_blocked: waiting on CTO",
    }) == (None, None)
    assert failure_causes.classify_failure_cause({
        "status": "no_deliverable",
        "mode": "workspace-write",
        "error": "orphaned_child_tasks: child-1; orchestrator_blocked: waiting on CTO",
    }) == (None, None)


@pytest.mark.parametrize("reason", ["no_commits_no_changes", "commit_count_unknown: count_missing"])
def test_comparison_detail_does_not_hide_pr_scope_or_split_daily_counts(reason):
    code = reason.partition(":")[0]
    record = {"status": "no_deliverable", "error": f"orphaned_child_tasks: child; {reason}"}
    assert failure_causes.classify_failure_cause(record) == ("nothing_pushed", code)
    assert not failure_causes.is_work_done_recorded_failed(record)
    record["pr_scope"] = ["42"]
    assert failure_causes.classify_failure_cause(record) == ("nothing_pushed", f"{code}_pr_scope")
    assert failure_causes.is_work_done_recorded_failed(record)


def test_pr_scope_false_failure_metric_excludes_real_no_deliverable_failures() -> None:
    """Defect class (#3501 F3): work_done_recorded_failed counts real pr_scope failures like outside_owned_paths."""
    assert failure_causes.is_work_done_recorded_failed({
        "status": "no_deliverable",
        "pr_scope": ["14532"],
        "error": "no_commits_or_unknown",
    }) is True
    assert failure_causes.is_work_done_recorded_failed({
        "status": "no_deliverable",
        "pr_scope": ["14532"],
        "error": "outside_owned_paths: docs/other.md",
    }) is False
    assert failure_causes.is_work_done_recorded_failed({
        "status": "no_deliverable",
        "pr_scope": ["all"],
        "error": "worktree_dirty_or_unknown",
    }) is False


def test_overflow_days_exits_one_with_error_and_generic_crashes_mark_named_cause_false(
    tmp_path: Path, capsys,
) -> None:
    """Defect class (#3501 F4, F5): huge --days raises unhandled OverflowError and generic crash fallbacks report named_cause=True."""
    rc = failure_causes.main(["--tasks-dir", str(tmp_path), "--days", "99999999"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err

    _write_record(
        tmp_path,
        "t-crash-generic-provider",
        status="crashed",
        error="provider exited unsuccessfully",
        finished_at="2026-12-24T10:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-crash-generic-supervisor",
        status="crashed",
        error="supervisor exited without a result",
        finished_at="2026-12-24T10:05:00+00:00",
    )
    report = failure_causes.count_failure_causes(
        start_date="2026-12-24",
        end_date="2026-12-24",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    crash_reasons = {item["reason"]: item for item in report["reasons"]["crashed"]}
    assert crash_reasons["provider_exited_unsuccessfully"]["named_cause"] is False
    assert crash_reasons["supervisor_exited_without_result"]["named_cause"] is False


def test_orphaned_child_tasks_prefix_stripped_before_exact_comparisons(tmp_path: Path) -> None:
    """Defect class (#3513 F6): leading 'orphaned_child_tasks: ...; ' hides pr_scope false failures, generic crashes, and outside_owned_paths."""
    scoped_prefixed = {
        "status": "no_deliverable",
        "pr_scope": ["1"],
        "error": "orphaned_child_tasks: c1; no_commits_or_unknown",
    }
    assert failure_causes.is_work_done_recorded_failed(scoped_prefixed) is True
    assert failure_causes.classify_failure_cause(scoped_prefixed) == (
        "nothing_pushed",
        "no_commits_or_unknown_pr_scope",
    )

    outside_prefixed = {
        "status": "no_deliverable",
        "error": "orphaned_child_tasks: c1; outside_owned_paths: a",
    }
    assert failure_causes.classify_failure_cause(outside_prefixed) == (None, None)

    report_prefixed = {
        "status": "failed",
        "error": "orphaned_child_tasks: c1, c2; changes_report_missing_or_invalid",
    }
    assert failure_causes.classify_failure_cause(report_prefixed) == (
        "report_form_wrong",
        "changes_report_missing_or_invalid",
    )
    assert failure_causes.is_work_done_recorded_failed(report_prefixed) is True

    _write_record(
        tmp_path,
        "t-crash-prefixed-provider",
        status="crashed",
        error="orphaned_child_tasks: c1; provider exited unsuccessfully",
        finished_at="2026-12-24T10:00:00+00:00",
    )
    report = failure_causes.count_failure_causes(
        start_date="2026-12-24",
        end_date="2026-12-24",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    crash_reasons = {item["reason"]: item for item in report["reasons"]["crashed"]}
    assert crash_reasons["provider_exited_unsuccessfully"]["total"] == 1
    assert crash_reasons["provider_exited_unsuccessfully"]["named_cause"] is False


def test_excludes_deferred_starts_while_still_counting_real_capacity_refusals(tmp_path: Path) -> None:
    """Defect class (#3325 AC-04/AC-05): failure_causes counts deferred starts as failed tasks or drops real refusals."""
    _write_record(
        tmp_path,
        "t-deferred-cadence",
        status="failed",
        never_started_reason="admission_capacity",
        admission_class="deferred",
        refusal_reason="subscription_capacity",
        error="admission_capacity: subscription_meter_defer=cadence",
        finished_at="2026-12-27T10:00:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-real-disk",
        status="failed",
        never_started_reason="admission_capacity",
        refusal_reason="disk_pressure",
        error="admission_capacity: disk full",
        finished_at="2026-12-27T10:05:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-real-conserve",
        status="failed",
        never_started_reason="admission_capacity",
        refusal_reason="subscription_capacity",
        error="admission_capacity: subscription_meter_defer=conserve",
        finished_at="2026-12-27T10:10:00+00:00",
    )
    _write_record(
        tmp_path,
        "t-launched-with-stale-marker",
        status="failed",
        pid=12345,
        never_started_reason="admission_capacity",
        admission_class="deferred",
        error="admission_capacity: launched",
        finished_at="2026-12-27T10:15:00+00:00",
    )

    report = failure_causes.count_failure_causes(
        start_date="2026-12-27",
        end_date="2026-12-27",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 28, 1, 0, tzinfo=UTC),
    )
    by_key = {row["key"]: row for row in report["rows"]}
    # Only the 2 real refusals + the launched record (contradictory launch evidence) count; the pre-launch deferral does not.
    assert by_key["start_refused_no_room"]["total"] == 3
    assert failure_causes.classify_failure_cause({
        "status": "failed",
        "never_started_reason": "admission_capacity",
        "admission_class": "deferred",
    }) == (None, None)


def test_delivered_old_reports_hot_placed_and_archived_local_do_not_count_as_failures(tmp_path: Path) -> None:
    """Defect class (#3494 AC-03, AC-05): failure_causes classifies old clean placed or archived delivered reports as failures."""
    import hashlib

    from lu_machinery.orchestration import stale_task_records

    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    report_prompt = "Card: #3494\nDelivery: report\n\nAudit.\n"
    report_body = "Findings report delivered cleanly.\n"

    # 1. Hot old placed clean delivered report (recorded as placement_commits_missing).
    placed_prompt = tmp_path / "t-placed-report.prompt"
    placed_result = tmp_path / "t-placed-report.result"
    placed_prompt.write_text(report_prompt, encoding="utf-8")
    placed_result.write_text(report_body, encoding="utf-8")
    placed_path = _write_record(
        tmp_path,
        "t-placed-report",
        status="no_deliverable",
        error="placement_commits_missing",
        no_deliverable_reason="placement_commits_missing",
        worktree_dirty_on_exit=False,
        commits_ahead=0,
        commit_count_reason=None,
        placement={"server": "host-peer", "no_changes": True},
        prompt_file=str(placed_prompt),
        prompt_sha256=_digest(report_prompt),
        result_file=str(placed_result),
        result_sha256=_digest(report_body),
        finished_at="2026-12-27T11:00:00+00:00",
    )

    # 2. Archived old local clean delivered report moved through stale_task_records._move_group
    # so the .result sidecar lives beside the archived record while record["result_file"] keeps the hot path.
    local_prompt = tmp_path / "t-archived-report.prompt"
    local_result = tmp_path / "t-archived-report.result"
    local_prompt.write_text(report_prompt, encoding="utf-8")
    local_result.write_text(report_body, encoding="utf-8")
    local_hot = _write_record(
        tmp_path,
        "t-archived-report",
        status="no_deliverable",
        error="no_commits_no_changes",
        no_deliverable_reason="no_commits_no_changes",
        worktree_dirty_on_exit=False,
        commits_ahead=0,
        commit_count_reason=None,
        prompt_file=str(local_prompt),
        prompt_sha256=_digest(report_prompt),
        result_file=str(local_result),
        result_sha256=_digest(report_body),
        finished_at="2026-12-27T11:05:00+00:00",
    )
    archive_dir = tmp_path / "archive"
    moved, problems = stale_task_records._move_group(
        local_hot, archive_dir, "20261227T120000Z", checked=os.lstat(local_hot),
    )
    assert not problems and moved
    assert not local_result.exists()
    archived_path = archive_dir / moved[0]

    # 3. Real lost placed and local runs (change order, no report) must still count as failures.
    change_prompt = tmp_path / "t-real-loss.prompt"
    change_prompt.write_text("Card: #3494\nDelivery: full-send\n\nChange.\n", encoding="utf-8")
    _write_record(
        tmp_path,
        "t-real-placed-loss",
        status="no_deliverable",
        error="placement_commits_missing",
        no_deliverable_reason="placement_commits_missing",
        worktree_dirty_on_exit=False,
        commits_ahead=0,
        placement={"server": "host-peer", "no_changes": True},
        prompt_file=str(change_prompt),
        result_file=str(placed_result),
        finished_at="2026-12-27T11:10:00+00:00",
    )

    placed_rec = json.loads(placed_path.read_text(encoding="utf-8"))
    archived_rec = json.loads(archived_path.read_text(encoding="utf-8"))
    assert failure_causes.classify_failure_cause(placed_rec, record_path=placed_path) == (None, None)
    assert failure_causes.classify_failure_cause(archived_rec, record_path=archived_path) == (None, None)

    report = failure_causes.count_failure_causes(
        start_date="2026-12-27",
        end_date="2026-12-27",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 28, 1, 0, tzinfo=UTC),
    )
    by_key = {row["key"]: row for row in report["rows"]}
    assert report["all_ended"]["total"] == 3
    assert by_key["placement_transfer_lost"]["total"] == 1
    assert by_key["nothing_pushed"]["total"] == 0


def test_counts_provider_safety_refusals_by_provider_and_ignores_quoted_failures(tmp_path: Path) -> None:
    """Defect class (#3170 AC-01/AC-04/AC-05): provider safety refusals (both new structured records and legacy
    codex: provider_policy_refusal strings) are missing from failure_causes, or ordinary failures quoting refusal
    words are miscounted as safety refusals."""
    _write_record(
        tmp_path,
        "debt28-guard-reads-r1b",
        agent="codex",
        mode="read-only",
        status="failed",
        error="codex: provider_policy_refusal (cyber_policy)",
        provider_safety_refusal={"cause": "provider_policy_refusal", "provider": "openai"},
        finished_at="2026-12-28T23:00:00+00:00",
    )
    # Historical record written before provider_safety_refusal existed still classifies by its closed error string.
    _write_record(
        tmp_path,
        "review-2394-r4b",
        agent="codex",
        mode="read-only",
        status="failed",
        error="codex: provider_policy_refusal (cyber_policy)",
        finished_at="2026-12-28T23:05:00+00:00",
    )
    _write_record(
        tmp_path,
        "agy-copyright-1",
        agent="agy",
        mode="workspace-write",
        status="failed",
        error="agy: output_content_filter (copyright)",
        provider_safety_refusal={"cause": "output_content_filter", "provider": "google"},
        finished_at="2026-12-28T23:10:00+00:00",
    )
    # False hit: ordinary no_commits_no_changes (like cto-triage4) or a failed run quoting the phrase.
    _write_record(
        tmp_path,
        "cto-triage4",
        agent="codex",
        mode="workspace-write",
        status="no_deliverable",
        error="no_commits_no_changes",
        finished_at="2026-12-28T23:15:00+00:00",
    )
    _write_record(
        tmp_path,
        "quoted-failure",
        agent="codex",
        mode="read-only",
        status="failed",
        error="codex: exited with status 1: test quoted This content was flagged for possible cybersecurity risk",
        finished_at="2026-12-28T23:20:00+00:00",
    )

    report = failure_causes.count_failure_causes(
        start_date="2026-12-28",
        end_date="2026-12-28",
        tasks_root=tmp_path,
        now=datetime(2026, 12, 29, 1, 0, tzinfo=UTC),
    )
    by_key = {row["key"]: row for row in report["rows"]}
    assert by_key["provider_safety_refusal"]["total"] == 3
    assert by_key["nothing_pushed"]["total"] == 1
    reasons = {item["reason"]: item["total"] for item in report["reasons"]["provider_safety_refusal"]}
    assert reasons == {
        "openai:provider_policy_refusal": 2,
        "google:output_content_filter": 1,
    }
