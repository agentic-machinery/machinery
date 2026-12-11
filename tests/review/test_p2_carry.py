"""Tests for every-round non-security P2 carry in ``record_cf_verdict`` (C-10586 part 1, #2540)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lu_machinery.orchestration import fleet_repos
from lu_machinery.orchestration import integration_sweep as sweep
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.review_lineage import check_lineage, lineage_runs
from tests.agent_runtime.product_roots import agent_runtime_roots as agent_runtime_roots
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.review.record_support import (
    BRANCH,
    REPOSITORY,
    SHA,
    facts_for,
    write_task,
)
from tests.review.record_support import (
    recorder_matcher as recorder_matcher,
)
from tests.review.record_support import (
    setup_record as _setup_record,
)


def setup_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **kwargs: object):
    result = _setup_record(monkeypatch, tmp_path, **kwargs)
    catalog = recorder.load_fleet_repos()
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *_a, **_kw: catalog)
    monkeypatch.setattr(
        recorder.GitHubAdapter,
        "pr_file_rows",
        lambda *_a, **_kw: [{"filename": "lu_machinery/common/helper.py", "status": "modified"}],
    )
    return result

_ANCHORED = {
    "trigger": {
        "actor": "An operator",
        "entry_point": "The review CLI",
        "producer": "A normal review run",
        "consequence": "A medium defect occurs",
    },
    "origin": {"kind": "new"},
}


def _finding(
    finding_id: str,
    *,
    priority: str = "P2",
    category: str = "correctness",
    path: str = "lu_machinery/common/helper.py",
) -> dict[str, object]:
    return {
        "id": finding_id,
        "title": f"Finding {finding_id}",
        "body": f"Evidenced finding {finding_id}.",
        "priority": priority,
        "confidence": 0.9,
        "category": category,
        "location": {"path": path, "start_line": 1, "end_line": 1, "claim_type": "present"},
        "verbatim": "value = state",
        "why_wrong": "State is stale.",
        "smallest_fix": "Refresh state before reading.",
        "sources": ["none"],
        **_ANCHORED,
    }


def _reply(
    findings: list[dict[str, object]],
    *,
    correctness: str = "incorrect",
    explanation: str = "VERDICT: REQUEST_CHANGES. Review complete.",
    review_complete: bool = True,
) -> str:
    return json.dumps({
        "schema_version": "code-review-findings.v1",
        "overall": {
            "correctness": correctness,
            "explanation": explanation,
            "confidence": 0.9,
            "review_complete": review_complete,
        },
        "findings": findings,
    })


def _outcomes(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / "model-stats" / "finding-outcomes.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
@pytest.mark.parametrize("profile", [None, "code", "infra"], ids=["default-code", "code", "infra"])
def test_round1_non_security_p2_only_rejection_publishes_approved_with_carried_residuals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile: str | None,
) -> None:
    """Defect class: a complete round-1 code or infra rejection with only non-security P2s (and P3s) outside
    security_paths.py blocks landing instead of publishing APPROVED with each carried ID listed as a residual (#2540)."""
    tasks, comments, calls = setup_record(monkeypatch, tmp_path)
    statuses: list[dict[str, object]] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **fields: statuses.append(fields))

    reply = _reply([
        _finding("F1", priority="P2", path="lu_machinery/common/helper.py"),
        _finding("F2", priority="P2", path="lu_machinery/common/other.py"),
        _finding("F3", priority="P3", path="lu_machinery/common/other.py"),
    ])
    updates: dict[str, object] = {"pr": 42}
    if profile is not None:
        updates["review_profile"] = profile
    write_task(tasks, reply=reply, **updates)

    # Confirm this is round 1 (not final_round).
    budget = recorder.budget_check(REPOSITORY, 42, task_root=tasks, head=SHA)
    assert budget["rounds_used"] == 0 and budget["final_round"] is False

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    body = comments[0]["body"]
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == "APPROVED"
    assert result["residuals"] == ["F1", "F2", "F3"]
    assert "VERDICT: APPROVED\n" in body
    assert "Residuals: F1 (P2), F2 (P2), F3 (P3)\n" in body
    assert reply in body
    assert calls["posts"] == 1 and statuses[0]["state"] == "success"

    runs = lineage_runs(tasks, repository=REPOSITORY, number=42, branch=BRANCH)
    assert check_lineage(runs=runs, comments=comments, login="fleet", approved=SHA, second_review=False)

    readback = recorder.read_verdict("review-one", pr_number=42, task_root=tasks)
    by_id = {item["finding_id"]: item for item in readback["findings"]}
    assert by_id["F1"]["carried"] is True and by_id["F2"]["carried"] is True


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_explicit_approve_with_carried_p2_lists_residuals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: an explicit APPROVE carrying non-security P2s drops them from the comment Residuals line and
    receipt residuals list (#2540)."""
    tasks, comments, _ = setup_record(monkeypatch, tmp_path)
    reply = _reply(
        [_finding("F1", priority="P2"), _finding("F2", priority="P3")],
        correctness="correct",
        explanation="VERDICT: APPROVE. Carrying medium finding F1.",
    )
    write_task(tasks, reply=reply, review_profile="infra", pr=42)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED"
    assert result["residuals"] == ["F1", "F2"]
    assert "Residuals: F1 (P2), F2 (P3)\n" in comments[0]["body"]


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
@pytest.mark.parametrize(
    ("blocker", "expected_required"),
    [
        pytest.param(
            _finding("F2", priority="P1", path="lu_machinery/common/helper.py"),
            ["F2"],
            id="p1-blocks",
        ),
        pytest.param(
            _finding("F2", priority="P2", category="security", path="lu_machinery/common/helper.py"),
            ["F2"],
            id="security-finding-blocks",
        ),
        pytest.param(
            _finding("F2", priority="P2", category="tests", path="tests/review/test_sample.py"),
            ["F2"],
            id="rule6-test-finding-blocks",
        ),
        pytest.param(
            _finding("F2", priority="P2", path="lu_machinery/review/record_cf_verdict.py"),
            ["F2"],
            id="security-path-p2-blocks",
        ),
        pytest.param(
            _finding("F2", priority="P2", path="lu_machinery/./review/record_cf_verdict.py"),
            ["F2"],
            id="security-path-dot-segment-p2-blocks",
        ),
    ],
)
def test_blocking_finding_alongside_carried_p2_keeps_rejection_and_excludes_carried_from_outcome_requirement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    blocker: dict[str, object],
    expected_required: list[str],
) -> None:
    """Defect class: a P1, security finding, rule 6 test finding, or security_paths.py P2 is wrongly carried as
    APPROVED, or a carried P2 alongside a real blocker is wrongly forced into REVIEW_OUTCOME_REQUIRED (#2540)."""
    tasks, comments, _ = setup_record(monkeypatch, tmp_path)
    statuses: list[dict[str, object]] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **fields: statuses.append(fields))

    reply = _reply([_finding("F1", priority="P2", path="lu_machinery/common/helper.py"), blocker])
    write_task(tasks, reply=reply, review_profile="code", pr=42)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == "CHANGES_REQUESTED"
    assert "residuals" not in result
    assert statuses[0]["state"] == "failure"
    requirements = [row for row in _outcomes(tmp_path) if row["kind"] == "verdict_requirement"]
    assert len(requirements) == 1 and requirements[0]["finding_ids"] == expected_required


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
@pytest.mark.parametrize(
    ("finding_path", "explanation", "expected_verdict"),
    [
        pytest.param(
            "lu_machinery/review/record_cf_verdict.py",
            "VERDICT: REQUEST_CHANGES. Security path P2 without sign-off.",
            "CHANGES_REQUESTED",
            id="security-path-p2-no-signoff",
        ),
        pytest.param(
            "lu_machinery/review/record_cf_verdict.py",
            f"{recorder.SECURITY_ATTESTATION}\nSecurity path P2 still blocks rejection upgrade.",
            "CHANGES_REQUESTED",
            id="security-path-p2-with-signoff",
        ),
        pytest.param(
            "lu_machinery/common/helper.py",
            "VERDICT: REQUEST_CHANGES. Critical PR without SECURITY_VERDICT sign-off.",
            "CHANGES_REQUESTED",
            id="critical-pr-non-security-path-p2-no-signoff",
        ),
        pytest.param(
            "lu_machinery/common/helper.py",
            f"{recorder.SECURITY_ATTESTATION}\nNon-security-path P2 carries after security sign-off.",
            "APPROVED",
            id="critical-pr-non-security-path-p2-with-signoff",
        ),
    ],
)
def test_security_path_pr_p2_carry_respects_path_and_security_verdict_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    finding_path: str,
    explanation: str,
    expected_verdict: str,
) -> None:
    """Defect class: a P2 on a security_paths.py path or a critical PR without SECURITY_VERDICT: PASS is wrongly
    promoted to APPROVED, or a critical rejection with only carried P2s deadlocks finding-outcome (#2540)."""
    tasks, comments, _ = setup_record(monkeypatch, tmp_path)
    monkeypatch.setattr(
        recorder,
        "pr_review_facts",
        lambda *_a, **_k: facts_for({"xai"}, changed_paths=("lu_machinery/review/record_cf_verdict.py",)),
    )
    reply = _reply([_finding("F1", priority="P2", path=finding_path)], explanation=explanation)
    write_task(tasks, reply=reply, review_profile="infra", review_risk="critical", pr=42)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == expected_verdict
    if expected_verdict == "APPROVED":
        assert result["residuals"] == ["F1"]
    else:
        assert "residuals" not in result
        if finding_path == "lu_machinery/common/helper.py":
            # Verdict rejected only because SECURITY_VERDICT: PASS was missing: finding_ids is empty and
            # verdict-level finding-outcome (finding_id=None) must succeed without deadlocking.
            requirements = [row for row in _outcomes(tmp_path) if row["kind"] == "verdict_requirement"]
            assert requirements[-1]["finding_ids"] == []
            labelled = recorder.record_finding_outcome(
                "review-one", pr_number=42, finding_id=None, label="fixed",
                evidence="Next head adds SECURITY_VERDICT: PASS sign-off.", task_root=tasks,
            )
            assert labelled["status"] == "recorded"


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
@pytest.mark.parametrize(
    ("case_updates", "findings", "reply_kwargs", "expected_verdict"),
    [
        pytest.param(
            {"review_profile": "security"},
            [_finding("F1", priority="P2")],
            {"explanation": f"{recorder.SECURITY_ATTESTATION}\nSecurity profile P2."},
            "CHANGES_REQUESTED",
            id="security-profile-does-not-carry-p2",
        ),
        pytest.param(
            {"review_profile": "code"},
            [],
            {"correctness": "uncertain", "explanation": "VERDICT: BLOCKED. Missing CI evidence."},
            "BLOCKED",
            id="blocked-verdict-stays-blocked",
        ),
        pytest.param(
            {"review_profile": "code"},
            [_finding("F1", priority="P2")],
            {"correctness": "incorrect", "explanation": "VERDICT: BLOCKED. Missing CI evidence."},
            "CHANGES_REQUESTED",
            id="blocked-token-in-explanation-never-carries",
        ),
        pytest.param(
            {"review_profile": "code"},
            [_finding("F1", priority="P2")],
            {"review_complete": False, "explanation": "VERDICT: REQUEST_CHANGES. Incomplete review."},
            "CHANGES_REQUESTED",
            id="incomplete-review-never-carries",
        ),
    ],
)
def test_non_eligible_profiles_blocked_and_incomplete_reviews_never_carry_p2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case_updates: dict[str, object],
    findings: list[dict[str, object]],
    reply_kwargs: dict[str, object],
    expected_verdict: str,
) -> None:
    """Defect class: a security-profile, BLOCKED, or incomplete review with only P2 findings is wrongly upgraded to
    APPROVED (#2540)."""
    tasks, comments, _ = setup_record(monkeypatch, tmp_path)
    reply = _reply(findings, **reply_kwargs)  # type: ignore[arg-type]
    write_task(tasks, reply=reply, pr=42, **case_updates)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == expected_verdict
    assert "residuals" not in result
