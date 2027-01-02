"""Unit tests for lu_machinery.ci.ci_timings shared helpers and cross-module parser guards."""

from __future__ import annotations

import pytest

from lu_machinery.ci.ci_timings import extract_pr_number
from lu_machinery.orchestration.fleet_repos import registered_repo
from tests.helpers.product_tree import configured_roots as configured_roots


def test_extract_pr_number() -> None:
    """Test extracting PR numbers from branch names."""
    assert extract_pr_number("gh-readonly-queue/main/pr-7170-0224500326cbe490cd890784f67741ca1d8ef65b") == 7170
    assert extract_pr_number("issue/7139-monitor-dual-host-slice") == 7139
    assert extract_pr_number("pull/6863") == 6863
    assert extract_pr_number("pr-4811") == 4811
    assert extract_pr_number("main") is None
    assert extract_pr_number("") is None
    assert extract_pr_number(None) is None


def test_secret_scan_scope_refuses_non_ascii_repository_and_unicode_digits(monkeypatch):
    """Defect class: non-ASCII repository slugs or Unicode decimal repository IDs pass secret_scan_scope validation."""
    from lu_machinery.ci import secret_scan_scope

    called = False

    def fail_if_called(_endpoint: str):
        nonlocal called
        called = True
        return {"artifacts": []}

    monkeypatch.setattr(secret_scan_scope, "_github_json", fail_if_called)
    with pytest.raises(secret_scan_scope.SecretScanScopeError):
        secret_scan_scope._last_scanned_head("learn-u\u212arainian/machinery", "12345", "refs/heads/main")
    with pytest.raises(secret_scan_scope.SecretScanScopeError):
        secret_scan_scope._last_scanned_head("learn-ukrainian/machinery", "\u0661\u0662\u0663", "refs/heads/main")
    assert called is False


def test_ci_timings_and_merge_queue_status_refuse_non_ascii_digits_and_repos(monkeypatch):
    """Defect class: Unicode PR digits or non-ASCII repo strings pass ci_timings or gh_merge_queue_status parsers."""
    from lu_machinery import gh_merge_queue_status
    from lu_machinery.ci import ci_timings

    assert ci_timings.extract_pr_number("pr-42-fix") == 42
    assert ci_timings.extract_pr_number("pr-\u0664\u0662-fix") is None
    assert ci_timings.extract_pr_number("pr-4\u0662") is None
    assert ci_timings.extract_pr_number("gh-readonly-queue/main/pr-\u0664\u0662-abcdef") is None
    with pytest.raises(ValueError, match="ASCII"):
        ci_timings.resolve_repository("\u00a0learn-ukrainian/machinery")
    monkeypatch.setenv("GITHUB_REPOSITORY", "learn-u\u212arainian/machinery")
    monkeypatch.setattr(ci_timings.subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no git")))
    assert ci_timings.resolve_repository(None) == registered_repo().github

    assert gh_merge_queue_status.parse_pr_identifier("#42") == 42
    with pytest.raises(ValueError, match="ASCII"):
        gh_merge_queue_status.parse_pr_identifier("#\u0664\u0662")
    with pytest.raises(ValueError, match="ASCII"):
        gh_merge_queue_status.parse_pr_identifier("\u00a042")


def test_machinery_readers_refuse_overlong_digit_captures_without_unbounded_int():
    """Defect class: unbounded regex digit captures passed to int() raise raw ValueError or convert huge ints."""
    import sys

    from lu_machinery import gh_merge_queue_status, release_cut
    from lu_machinery.ci import check_agent_attribution, ci_timings, queue_review_gate
    from lu_machinery.hygiene import branch_sweep
    from lu_machinery.orchestration import merge_queue_keeper, postmerge_criteria
    from lu_machinery.publish import github as publish_github

    huge = "9" * 5000
    prev_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        assert ci_timings.extract_pr_number(f"gh-readonly-queue/main/pr-{huge}-abcdef") is None
        assert ci_timings.extract_pr_number(f"pr-{huge}") is None

        for bad_pr in (f"https://github.com/o/r/pull/{huge}", f"pr-{huge}", huge, f"feature-123-pr-{huge}"):
            with pytest.raises(ValueError, match="Could not parse pull request number"):
                gh_merge_queue_status.parse_pr_identifier(bad_pr)

        assert check_agent_attribution.pr_number_from_subject(f"fix: subject (#{huge})") is None
        assert check_agent_attribution.pr_number_from_subject("fix: subject (#42)") == 42

        base_sha = "a" * 40
        head_sha = "b" * 40
        with pytest.raises(queue_review_gate.GateError, match="merge_group event unreadable"):
            queue_review_gate.parse_event(
                {
                    "action": "checks_requested",
                    "repository": {"full_name": "learn-ukrainian/machinery"},
                    "merge_group": {
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                        "base_ref": "refs/heads/main",
                        "head_ref": f"refs/heads/gh-readonly-queue/main/pr-{huge}-{base_sha}",
                    },
                }
            )

        assert branch_sweep._numbers(branch_sweep._ISSUE_NUMBER_RE, f"issue-{huge}") == []
        assert branch_sweep._numbers(branch_sweep._ISSUE_NUMBER_RE, "issue-420") == [420]

        assert merge_queue_keeper._failed_check_run_ids(
            [
                {"head_sha": head_sha, "conclusion": "failure", "details_url": f"https://github.com/o/r/actions/runs/{huge}"},
                {"head_sha": head_sha, "conclusion": "failure", "details_url": "https://github.com/o/r/actions/runs/123\u0664"},
            ],
            head_sha,
        ) == []
        assert merge_queue_keeper._failed_check_run_ids(
            [{"head_sha": head_sha, "conclusion": "failure", "details_url": "https://github.com/o/r/actions/runs/123/job/9"}],
            head_sha,
        ) == [123]

        with pytest.raises(ValueError, match="invalid closing issue URL"):
            postmerge_criteria.closing_issues(
                {"closingIssuesReferences": [{"url": f"https://github.com/o/r/issues/{huge}"}], "body": ""},
                "o/r",
            )
        assert postmerge_criteria.closing_issues(
            {"closingIssuesReferences": [], "body": f"Fixes #{huge} and Fixes #42"},
            "o/r",
        ) == [("o/r", 42)]

        with pytest.raises(release_cut.CutError, match="not a release version"):
            release_cut.next_version(f"0.1.{huge}")
        with pytest.raises(release_cut.CutError, match="no pull request URL"):
            release_cut.pr_number(f"https://github.com/o/r/pull/{huge}")
        assert release_cut.pr_number("https://github.com/o/r/pull/42") == 42

        from lu_machinery.review import closeout_cli

        with pytest.raises(SystemExit) as exc_info:
            closeout_cli.main(["target", "--mode", "pr", "--pr", "1" * 20])
        assert exc_info.value.code == 2
        with pytest.raises(SystemExit) as exc_info:
            postmerge_criteria.main(["--pr", "1" * 20])
        assert exc_info.value.code == 2

        assert publish_github._created_resource_number(
            f"https://github.com/learn-ukrainian/machinery/pull/{huge}", kind="pull"
        ) is None
        assert publish_github._created_resource_number(
            "https://github.com/learn-ukrainian/machinery/pull/42", kind="pull"
        ) == 42
        assert publish_github._pr_closing_issues(
            f"Fixes #{huge} and Fixes https://github.com/learn-ukrainian/machinery/issues/{huge} and Fixes #42",
            "learn-ukrainian/machinery",
        ) == [42]
        with pytest.raises(SystemExit) as exc_info:
            publish_github._parse_args(["pr-comment", "--number", "1" * 20, "--body", "hi"])
        assert exc_info.value.code == 2
        with pytest.raises(SystemExit) as exc_info:
            publish_github._parse_args(["read", "pr-view", "--number", "1" * 20])
        assert exc_info.value.code == 2
    finally:
        sys.set_int_max_str_digits(prev_limit)


pytestmark = [pytest.mark.usefixtures('github_command_boundary')]
