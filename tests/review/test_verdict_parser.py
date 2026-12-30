"""Incomplete review replies cannot authorize a merge (#12254) and every-round P2 carry (#2540)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from lu_machinery.dispatcher.worker import _format_correction
from lu_machinery.orchestration import fleet_repos
from lu_machinery.orchestration import integration_sweep as sweep
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.record_cf_verdict import RecordError, normalize_verdict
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


def test_truncated_findings_block_beside_approve_is_inconclusive():
    """Defect class: a cut-off review reads as an approval."""
    reply = (
        'VERDICT: APPROVE\n\n```json\n'
        '{"schema_version":"code-review-findings.v1",'
        '"findings":[{"priority":"P1","body":"cut off'
    )
    with pytest.raises(RecordError, match=r"inconclusive.*findings"):
        normalize_verdict(reply)
    review = {"schema_version": 2, "require_review_verdict": True, "review_profile": "code"}
    assert _format_correction(review, reply, 0) is None


def test_reply_stating_incomplete_review_is_inconclusive():
    """Defect class: an unfinished review reads as an approval."""
    reply = "VERDICT: APPROVE\n\nI could not finish checking the lesson activities."
    with pytest.raises(RecordError, match=r"inconclusive.*incomplete"):
        normalize_verdict(reply)


def _approval(explanation="All checks pass.", **overall):
    return {
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "correct", "explanation": explanation, "confidence": 0.9, "review_complete": True,
                    **overall},
        "findings": [],
    }


_GOOD = json.dumps(_approval())
_FENCE = "```json\n" + _GOOD + "\n```"


@pytest.mark.parametrize("raw, reason", [
    ("VERDICT: APPROVE\n\nAll checks pass.", "review_envelope_invalid_headers"),
    ("Here is my review.\n" + _GOOD, "non_json_or_chatter"),
    (_GOOD.replace('"review_complete": true', '"review_complete": false, "review_complete": true'),
     "review_json_unreadable"),
    (_GOOD[:-1] + ', "findings": []}', "review_json_unreadable"),
    (json.dumps({key: value for key, value in _approval().items() if key != "schema_version"}),
     "schema_violation:\\(root\\)"),
    (_GOOD.replace("code-review-findings.v1", "code-review-findings.v2"), "schema_violation:schema_version"),
    (json.dumps({**_approval(), "findings": [], "nested": {"overall": {"review_complete": True}}}),
     "schema_violation:\\(root\\)"),
    (json.dumps(_approval('{"overall": {"review_complete": true}}', review_complete=False)),
     "review_completion_not_attested"),
    (_GOOD + "\n" + _GOOD, "non_json_or_chatter"),
    (_FENCE + "\n\n" + _FENCE, "non_json_or_chatter"),
    ("```json\n" + _GOOD + "\n", "non_json_or_chatter"),
    ("VERDICT: REQUEST_CHANGES\nSCORE: 9/10\n\n" + _FENCE + "\n", "review_envelope_verdict_mismatch"),
    ("VERDICT: APPROVE\nSCORE: 9/10\n\n" + _FENCE + "\n\n" + json.dumps(_approval(review_complete=False)),
     "review_envelope_requires_one_json_block"),
    ("VERDICT: APPROVE\nSCORE: 9/10\n\n" + json.dumps(_approval(correctness="incorrect")) + "\n\n" + _FENCE,
     "review_envelope_requires_one_json_block"),
    ("VERDICT: APPROVE\nSCORE: 9/10\n\n" + _FENCE + '\n\n{"missing_capabilities": ["shell"]}',
     "review_envelope_requires_one_json_block"),
    ("VERDICT: APPROVE\nSCORE: 9/10\n\n" + _FENCE + "\n\n" + _GOOD[:-1] + ', "findings": []}',
     "review_envelope_unreadable"),
], ids=["prose-only", "prose-then-object", "duplicate-key-nested", "duplicate-key-root", "no-schema-version",
        "unsupported-schema-version", "nested-attestation", "quoted-attestation", "two-objects", "two-fences",
        "unclosed-fence", "envelope-verdict-mismatch", "envelope-unfenced-false", "envelope-unfenced-incorrect",
        "envelope-unfenced-capabilities", "envelope-unfenced-duplicate-key"])
def test_strict_parser_refuses_untyped_or_ambiguous_approval(raw, reason):
    """Defect class: lossy or permissive decode admits an approval.

    Receipt sealing and approval recording read the reply with the same strict reader and refuse each shape
    by the same typed reason; bare JSON, one whole closed fence and the review envelope still approve.
    """
    from lu_machinery.review.record_cf_verdict import _completion_refusal
    from lu_machinery.review.review_contract import ContractError, canonical_receipt_payload

    with pytest.raises(ContractError, match=rf"^{reason}"):
        canonical_receipt_payload(raw)
    assert re.match(reason, _completion_refusal(raw) or "")
    envelope = "VERDICT: APPROVE\nSCORE: 9/10\n\n" + _FENCE + "\n"
    for accepted in (_GOOD, _FENCE, envelope):
        assert canonical_receipt_payload(accepted) == _approval()
        assert _completion_refusal(accepted) is None


_ADMISSION = "I could not finish the review."


@pytest.mark.parametrize("explanation, blocks", [
    ("Summary\n" + _ADMISSION, True),
    (f"<div>Summary<hgroup>{_ADMISSION}</hgroup></div>", True),
    (f"<div>Summary<fieldset>{_ADMISSION}</fieldset></div>", True),
    (f"|a|b|\n|-|-|\n|ok|{_ADMISSION}|", True),
    (f"a|b\n-|-\nok|{_ADMISSION}", True),
    (f"The fixture is `{_ADMISSION}` and passes.", False),
    (f'The fixture says: "Expected \\| {_ADMISSION}"', False),
    (f'| a | b |\n|---|---|\n| ok | The fixture says: "Expected \\| {_ADMISSION}" |', False),
], ids=["plain", "html-hgroup", "html-fieldset", "gfm-unpadded", "gfm-no-outer-pipes", "code-span",
        "escaped-pipe-quote", "escaped-pipe-cell"])
def test_admission_contradiction_blocks_and_quoted_example_passes(explanation, blocks):
    """Control: an attested approval whose own prose admits the review is unfinished still blocks; a quoted one passes."""
    from lu_machinery.review.record_cf_verdict import _completion_refusal
    from lu_machinery.review.review_contract import ContractError, canonical_receipt_payload

    raw = json.dumps(_approval(explanation))
    if blocks:
        with pytest.raises(ContractError, match=r"^review_declares_incomplete"):
            canonical_receipt_payload(raw)
        assert _completion_refusal(raw) == "review_declares_incomplete"
    else:
        assert canonical_receipt_payload(raw) == _approval(explanation)
        assert _completion_refusal(raw) is None


_ANCHORED = {
    "trigger": {
        "actor": "An operator",
        "entry_point": "The review CLI",
        "producer": "A normal review run",
        "consequence": "A medium defect occurs",
    },
    "origin": {"kind": "new"},
}


def _setup_p2_carry_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **kwargs: object):
    result = _setup_record(monkeypatch, tmp_path, **kwargs)
    catalog = recorder.load_fleet_repos()
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda *_a, **_kw: catalog)
    monkeypatch.setattr(
        recorder.GitHubAdapter,
        "pr_file_rows",
        lambda *_a, **_kw: [{"filename": "lu_machinery/common/helper.py", "status": "modified"}],
    )
    return result


def _p2_finding(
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


def _p2_reply(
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


def _p2_outcomes(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / "model-stats" / "finding-outcomes.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
@pytest.mark.parametrize("profile", [None, "code", "infra"], ids=["default-code", "code", "infra"])
def test_round1_non_security_p2_only_rejection_publishes_approved_with_carried_residuals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile: str | None,
) -> None:
    """Defect class: a complete round-1 code or infra rejection with only non-security P2s (and P3s) outside
    security_paths.py blocks landing instead of publishing APPROVED with each carried ID listed as a residual (#2540)."""
    tasks, comments, calls = _setup_p2_carry_record(monkeypatch, tmp_path)
    statuses: list[dict[str, object]] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **fields: statuses.append(fields))

    reply = _p2_reply([
        _p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py"),
        _p2_finding("F2", priority="P2", path="lu_machinery/common/other.py"),
        _p2_finding("F3", priority="P3", path="lu_machinery/common/other.py"),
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
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    reply = _p2_reply(
        [_p2_finding("F1", priority="P2"), _p2_finding("F2", priority="P3")],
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
            _p2_finding("F2", priority="P1", path="lu_machinery/common/helper.py"),
            ["F2"],
            id="p1-blocks",
        ),
        pytest.param(
            _p2_finding("F2", priority="P2", category="security", path="lu_machinery/common/helper.py"),
            ["F2"],
            id="security-finding-blocks",
        ),
        pytest.param(
            _p2_finding("F2", priority="P2", category="tests", path="tests/review/test_sample.py"),
            ["F2"],
            id="rule6-test-finding-blocks",
        ),
        pytest.param(
            _p2_finding("F2", priority="P2", path="lu_machinery/review/record_cf_verdict.py"),
            ["F2"],
            id="security-path-p2-blocks",
        ),
        pytest.param(
            _p2_finding("F2", priority="P2", path="lu_machinery/./review/record_cf_verdict.py"),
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
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    statuses: list[dict[str, object]] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **fields: statuses.append(fields))

    reply = _p2_reply([_p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py"), blocker])
    write_task(tasks, reply=reply, review_profile="code", pr=42)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == "CHANGES_REQUESTED"
    assert "residuals" not in result
    assert statuses[0]["state"] == "failure"
    requirements = [row for row in _p2_outcomes(tmp_path) if row["kind"] == "verdict_requirement"]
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
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    monkeypatch.setattr(
        recorder,
        "pr_review_facts",
        lambda *_a, **_k: facts_for({"xai"}, changed_paths=("lu_machinery/review/record_cf_verdict.py",)),
    )
    reply = _p2_reply([_p2_finding("F1", priority="P2", path=finding_path)], explanation=explanation)
    write_task(
        tasks,
        reply=reply,
        review_profile="infra",
        review_risk="critical",
        pr=42,
        result_sha256=hashlib.sha256(reply.encode("utf-8")).hexdigest(),
    )

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == expected_verdict
    if expected_verdict == "APPROVED":
        assert result["residuals"] == ["F1"]
        assert "Withheld findings: 1\n" in comments[0]["body"]
        assert "Findings are held privately.\n" in comments[0]["body"]
        assert "Residuals: F1 (P2)\n" in comments[0]["body"]
        assert "<details>" not in comments[0]["body"]
    else:
        assert "residuals" not in result
        assert "Residuals:" not in comments[0]["body"]
        if finding_path == "lu_machinery/common/helper.py":
            requirements = [row for row in _p2_outcomes(tmp_path) if row["kind"] == "verdict_requirement"]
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
            [_p2_finding("F1", priority="P2")],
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
            [_p2_finding("F1", priority="P2")],
            {"correctness": "incorrect", "explanation": "VERDICT: BLOCKED. Missing CI evidence."},
            "CHANGES_REQUESTED",
            id="blocked-token-in-explanation-never-carries",
        ),
        pytest.param(
            {"review_profile": "code"},
            [_p2_finding("F1", priority="P2")],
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
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    reply = _p2_reply(findings, **reply_kwargs)  # type: ignore[arg-type]
    write_task(tasks, reply=reply, pr=42, **case_updates)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == sweep.lookup_verdict(comments, SHA, "fleet").state == expected_verdict
    assert "residuals" not in result


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
@pytest.mark.parametrize(
    ("review_profile", "finding", "explanation"),
    [
        pytest.param(
            "code",
            _p2_finding("F1", priority="P2", category="tests", path="tests/review/test_sample.py"),
            "VERDICT: APPROVE. Rule 6 test finding should still block.",
            id="explicit-approve-rule6-tests-p2",
        ),
        pytest.param(
            "infra",
            _p2_finding("F1", priority="P2", path="lu_machinery/review/record_cf_verdict.py"),
            f"{recorder.SECURITY_ATTESTATION}\nSecurity path P2 must block explicit approval.",
            id="explicit-approve-security-path-p2",
        ),
        pytest.param(
            "infra",
            _p2_finding("F1", priority="P2", path="lu_machinery/./review/record_cf_verdict.py"),
            f"{recorder.SECURITY_ATTESTATION}\nDot-segment security path P2 must block explicit approval.",
            id="explicit-approve-security-path-dot-segment-p2",
        ),
        pytest.param(
            "security",
            _p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py"),
            f"{recorder.SECURITY_ATTESTATION}\nSecurity profile P2 must block explicit approval.",
            id="explicit-approve-security-profile-p2",
        ),
    ],
)
def test_explicit_approve_refuses_blocking_p2_classes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    review_profile: str,
    finding: dict[str, object],
    explanation: str,
) -> None:
    """Defect class: an explicit APPROVE (overall.correctness='correct') bypasses finding-level blocking P2 exclusions
    (rule 6 tests, security_paths.py paths, or non-carry profiles) and publishes a merge-eligible approval (#2540)."""
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    reply = _p2_reply([finding], correctness="correct", explanation=explanation)
    write_task(tasks, reply=reply, review_profile=review_profile, pr=42)

    with pytest.raises(RecordError, match=r"COMPLETION_ATTESTATION_REFUSED:.*blocking finding\(s\): F1"):
        recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert comments == []


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_explicit_approve_with_carried_p2_and_follow_up_keeps_all_residuals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: an explicit APPROVE mixing an eligible carried P2 with a rule 1 or rule 3 follow-up clears the
    entire residual list, hiding the carried P2 from the PR comment and result receipt (#2540)."""
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    carried_p2 = _p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py")
    outside_follow_up = {
        **_p2_finding("F2", priority="P2", path="lu_machinery/review/record_cf_verdict.py"),
        "origin": {"kind": "pre_existing", "outside_obligation": "Unrelated legacy path outside this PR."},
    }
    missing_trigger_follow_up = {
        **_p2_finding("F3", priority="P2", path="lu_machinery/common/helper.py"),
        "trigger": None,
    }
    reply = _p2_reply(
        [carried_p2, outside_follow_up, missing_trigger_follow_up],
        correctness="correct",
        explanation="VERDICT: APPROVE. Carrying F1 alongside follow-ups F2 and F3.",
    )
    write_task(tasks, reply=reply, review_profile="code", pr=42)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED"
    assert result["residuals"] == ["F1", "F2", "F3"]
    assert result["follow_ups"] == ["F2", "F3"]
    assert "Residuals: F1 (P2), F2 (P2), F3 (P2)\n" in comments[0]["body"]
    readback = recorder.read_verdict("review-one", pr_number=42, task_root=tasks)
    by_id = {item["finding_id"]: item for item in readback["findings"]}
    assert by_id["F1"].get("carried") is True and "follow_up" not in by_id["F1"]
    assert by_id["F2"].get("follow_up") is True and "carried" not in by_id["F2"]
    assert by_id["F3"].get("follow_up") is True and "carried" not in by_id["F3"]


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_explicit_approve_with_carried_p2_and_p1_follow_up_publishes_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: a complete explicit approval (overall.correctness='correct') combining an eligible carried P2
    with a P1-rated follow-up (origin=null) normalizes to CHANGES_REQUESTED and is refused by _completion_refusal's
    correctness=='incorrect' check, publishing CHANGES_REQUESTED without residuals instead of APPROVED (#2540 F2)."""
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    carried_p2 = _p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py")
    p1_follow_up = {
        **_p2_finding("F2", priority="P1", path="lu_machinery/common/helper.py"),
        "origin": None,
    }
    reply = _p2_reply(
        [carried_p2, p1_follow_up],
        correctness="correct",
        explanation="Carrying eligible P2 F1 alongside P1-rated follow-up F2 without origin evidence.",
    )
    write_task(tasks, reply=reply, review_profile="code", pr=42)

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED"
    assert result["residuals"] == ["F1", "F2"]
    assert result["follow_ups"] == ["F2"]
    assert "Residuals: F1 (P2), F2 (P1)\n" in comments[0]["body"]
    assert recorder.published_verdicts("CHANGES_REQUESTED", reply, {"review_profile": "code"}) == frozenset({
        "CHANGES_REQUESTED",
        "APPROVED",
    })

    # Negative controls: uncertain, incomplete, or blocking P1 on a correct reply must still stay CHANGES_REQUESTED.
    for case_id, bad_reply in [
        (
            "uncertain",
            _p2_reply(
                [carried_p2, p1_follow_up],
                correctness="uncertain",
                explanation="Uncertain review with only non-blocking findings must not approve.",
            ),
        ),
        (
            "incomplete",
            _p2_reply(
                [carried_p2, p1_follow_up],
                correctness="correct",
                review_complete=False,
                explanation="Incomplete review with P1 follow-up must not approve.",
            ),
        ),
        (
            "blocking-p1",
            _p2_reply(
                [carried_p2, _p2_finding("F2", priority="P1", path="lu_machinery/common/helper.py")],
                correctness="correct",
                explanation="Blocking P1 with full trigger and origin must never approve.",
            ),
        ),
    ]:
        case_tasks, case_comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path / case_id)
        write_task(case_tasks, task_id=f"review-{case_id}", reply=bad_reply, review_profile="code", pr=42)
        bad_result = recorder.record(
            f"review-{case_id}", pr_number=42, task_root=case_tasks, lock_root=tmp_path / case_id / "locks",
        )
        assert bad_result["verdict"] == "CHANGES_REQUESTED", case_id
        assert "residuals" not in bad_result, case_id
        assert "Residuals:" not in case_comments[0]["body"], case_id


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_critical_withheld_approval_posts_residuals_and_keeps_reply_private(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: a security-sensitive or critical APPROVED review with carried P2 and P1 follow-up residuals
    publishes a withheld comment that omits the public Residuals: line required by AC-01, or fails parse_marker /
    republish_withheld round-trips (#2540 F5)."""
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    monkeypatch.setattr(
        recorder,
        "pr_review_facts",
        lambda *_a, **_k: facts_for({"xai"}, changed_paths=("lu_machinery/review/record_cf_verdict.py",)),
    )
    carried_p2 = _p2_finding("Authorship:docs", priority="P2", path="lu_machinery/common/helper.py")
    sec_kw_p2 = {
        **_p2_finding("SECURITY_VERDICT:docs", priority="P2", path="lu_machinery/common/helper.py"),
        "title": "Minor docs mismatch",
        "body": "Medium-severity defect body.",
    }
    p1_follow_up = {
        **_p2_finding("Review:follow-up", priority="P1", path="lu_machinery/common/helper.py"),
        "origin": None,
    }
    reply = _p2_reply(
        [carried_p2, sec_kw_p2, p1_follow_up],
        correctness="correct",
        explanation=(
            f"{recorder.SECURITY_ATTESTATION}\n"
            "Critical approval carrying two P2s and one P1 follow-up."
        ),
    )
    write_task(
        tasks,
        reply=reply,
        review_profile="infra",
        review_risk="critical",
        pr=42,
        result_sha256=hashlib.sha256(reply.encode("utf-8")).hexdigest(),
    )

    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED"
    assert result["residuals"] == ["Authorship:docs", "SECURITY_VERDICT:docs", "Review:follow-up"]
    assert result["follow_ups"] == ["Review:follow-up"]
    body = comments[0]["body"]
    assert "Withheld findings: 3\n" in body
    assert "Findings are held privately.\n" in body
    assert "Residuals: Authorship:docs (P2), SECURITY_VERDICT:docs (P2), Review:follow-up (P1)\n" in body
    assert "<details>" not in body
    assert "Medium-severity defect body." not in body
    assert sweep.parse_marker(body) is not None
    assert sweep.lookup_verdict(comments, SHA, "fleet").state == "APPROVED"

    # republish_withheld accepts both the new withheld comment (with Residuals:) and a legacy one without it.
    republished = recorder.republish_withheld("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert republished["comment"] == "posted"
    assert (
        "Residuals: Authorship:docs (P2), SECURITY_VERDICT:docs (P2), Review:follow-up (P1)\n" in comments[-1]["body"]
        and "<details>" in comments[-1]["body"]
    )

    legacy_comments = [
        {
            **comments[0],
            "body": body.replace(
                "Residuals: Authorship:docs (P2), SECURITY_VERDICT:docs (P2), Review:follow-up (P1)\n\n", ""
            ),
        }
    ]
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda _self, _repo, _pr: legacy_comments)
    legacy_republished = recorder.republish_withheld(
        "review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks",
    )
    assert legacy_republished["comment"] == "posted"

    # An unpromoted rejection with SECURITY_VERDICT: PASS and carried SECURITY_VERDICT:docs also upgrades cleanly,
    # whereas a genuine security-category finding or SECURITY_VERDICT: FAIL in body still refuses approval (F6).
    upgrade_reply = _p2_reply(
        [sec_kw_p2],
        correctness="incorrect",
        explanation=f"{recorder.SECURITY_ATTESTATION}\nOnly carried P2 remains.",
    )
    assert recorder._security_signals(upgrade_reply).open is False
    assert recorder._signed_off(upgrade_reply, recorder._security_signals(upgrade_reply)) is True
    assert recorder._completion_refusal(upgrade_reply, allow_p3_only=True, carry_p2=True) is None
    recorder._require_security_approval(upgrade_reply, critical=True, critical_seat=True, inherited=())

    real_sec_finding = {**sec_kw_p2, "category": "security"}
    real_sec_reply = _p2_reply(
        [real_sec_finding],
        correctness="correct",
        explanation=f"{recorder.SECURITY_ATTESTATION}\nReal security finding.",
    )
    assert recorder._security_signals(real_sec_reply).open is True
    assert recorder._security_signals(real_sec_reply).security_findings == ("SECURITY_VERDICT:docs",)
    with pytest.raises(RecordError, match="SECURITY_APPROVAL_REFUSED"):
        recorder._require_security_approval(real_sec_reply, critical=True, critical_seat=True, inherited=())

    fail_in_body_reply = _p2_reply(
        [{**sec_kw_p2, "body": "SECURITY_VERDICT: FAIL in finding body."}],
        correctness="correct",
        explanation=f"{recorder.SECURITY_ATTESTATION}\nBody carries FAIL.",
    )
    assert recorder._security_signals(fail_in_body_reply).open is True
    with pytest.raises(RecordError, match="SECURITY_APPROVAL_REFUSED"):
        recorder._require_security_approval(fail_in_body_reply, critical=True, critical_seat=True, inherited=())


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_historical_blocking_p2_readback_and_outcome_honor_recorded_disposition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: verdict readback or finding-outcome recomputes P2 carry from the current rule on a historical
    rejection, mislabeling a recorded blocking P2 as carried or accepting a verdict-level label without --finding
    (#2540)."""
    from lu_machinery.api import model_stats_rows

    tasks, _, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    p2_reply = _p2_reply([_p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py")])
    started = "2026-04-14T10:00:00+00:00"
    write_task(tasks, task_id="review-historical", reply=p2_reply, review_profile="code", pr=42, started_at=started)
    pub_entry = model_stats_rows.publication(
        task_id="review-historical",
        repository=REPOSITORY,
        pr=42,
        head=SHA,
        verdict="CHANGES_REQUESTED",
        published_at="2026-04-14T10:01:00Z",
    )
    model_stats_rows.record_publications(tmp_path, [pub_entry])
    requirement = model_stats_rows.verdict_outcome(
        task_id="review-historical",
        repository=REPOSITORY,
        pr=42,
        head=SHA,
        started_at=started,
        recorded_at="2026-04-14T10:01:00+00:00",
        finding_ids=["F1"],
        reviewer_model="gpt-5.4",
    )
    model_stats_rows.record_finding_outcomes(tmp_path, [requirement])

    hist_readback = recorder.read_verdict("review-historical", pr_number=42, task_root=tasks)
    assert hist_readback["findings"] == [{
        "finding_id": "F1",
        "priority": "P2",
        "outcome": "pending",
        "source": "none",
        "label": None,
        "contested": False,
    }]
    with pytest.raises(RecordError, match="pass --finding"):
        recorder.record_finding_outcome(
            "review-historical", pr_number=42, finding_id=None, label="fixed",
            evidence="Attempt to bypass historical finding requirement.", task_root=tasks,
        )

    # Legacy pre-requirement rejection (no verdict_requirement row): still treated as blocking, not carried.
    write_task(tasks, task_id="review-legacy", reply=p2_reply, review_profile="code", pr=42, started_at=started)
    model_stats_rows.record_publications(tmp_path, [model_stats_rows.publication(
        task_id="review-legacy",
        repository=REPOSITORY,
        pr=42,
        head=SHA,
        verdict="CHANGES_REQUESTED",
        published_at="2026-04-14T10:01:00Z",
    )])
    legacy_readback = recorder.read_verdict("review-legacy", pr_number=42, task_root=tasks)
    assert "carried" not in legacy_readback["findings"][0]
    with pytest.raises(RecordError, match="pass --finding"):
        recorder.record_finding_outcome(
            "review-legacy", pr_number=42, finding_id=None, label="fixed",
            evidence="Attempt to bypass legacy finding requirement.", task_root=tasks,
        )

    # Contrast: new rejection with carried P2 F1 alongside blocking P1 F2 keeps F1 carried and F2 non-carried.
    mixed_reply = _p2_reply([
        _p2_finding("F1", priority="P2", path="lu_machinery/common/helper.py"),
        _p2_finding("F2", priority="P1", path="lu_machinery/common/helper.py"),
    ])
    write_task(tasks, task_id="review-mixed", reply=mixed_reply, review_profile="code", pr=42)
    recorder.record("review-mixed", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    mixed_readback = recorder.read_verdict("review-mixed", pr_number=42, task_root=tasks)
    by_id = {item["finding_id"]: item for item in mixed_readback["findings"]}
    assert by_id["F1"].get("carried") is True
    assert "carried" not in by_id["F2"]


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_carried_p2_in_rejection_excluded_from_finding_outcomes_contests_and_resolutions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: outcome labeling, contest matching, and automatic diff resolutions treat a carried P2 from a
    tracked rejection as a blocking finding, accepting --finding for it, matching CONTEST against it, or writing a
    spurious refuted resolution when its file stays untouched (#2540 F7)."""
    import dataclasses
    import os
    import subprocess

    repo = tmp_path / "synthetic-repo"
    repo.mkdir()
    git_env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "empty-gitconfig"),
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], env=git_env, capture_output=True, text=True, check=True, timeout=30,
        ).stdout.strip()

    git("init", "-b", "main")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("y = 1\n", encoding="utf-8")
    git("add", "a.py", "b.py")
    git("commit", "-m", "initial")
    head1 = git("rev-parse", "HEAD")

    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    git("add", "a.py")
    git("commit", "-m", "fix a.py only; b.py stays untouched for carried P2")
    head2 = git("rev-parse", "HEAD")

    head_state = {"sha": head1}
    tasks, _comments, _calls = _setup_p2_carry_record(monkeypatch, tmp_path)
    monkeypatch.setattr(recorder, "_review_repository_root", lambda *_a, **_k: repo)
    monkeypatch.setattr(recorder, "_pr", lambda *_a, **_k: {
        "number": 42, "headRefName": "codex/42", "headRefOid": head_state["sha"], "state": "OPEN",
    })
    monkeypatch.setattr(
        recorder,
        "pr_review_facts",
        lambda *_a, **_k: dataclasses.replace(
            facts_for({"anthropic"}, changed_paths=("a.py", "b.py")), head_sha=head_state["sha"],
        ),
    )

    r1_reply = _p2_reply([
        _p2_finding("F1", priority="P1", path="a.py"),
        _p2_finding("F2", priority="P2", path="b.py"),
    ])
    write_task(
        tasks, task_id="rev-r1", worktree_base_sha=head1, reply=r1_reply, review_profile="code", pr=42,
        started_at="2026-09-23T12:00:00.000001+00:00",
    )
    r1 = recorder.record("rev-r1", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert r1["verdict"] == "CHANGES_REQUESTED"

    # Carried P2 F2 is excluded from recorded blocking IDs: explicit --finding F2 must be refused.
    with pytest.raises(RecordError, match="not a blocking finding"):
        recorder.record_finding_outcome(
            "rev-r1", pr_number=42, finding_id="F2", label="fixed", evidence=None, task_root=tasks,
        )
    assert recorder.record_finding_outcome(
        "rev-r1", pr_number=42, finding_id="F1", label="fixed", evidence=None, task_root=tasks,
    )["status"] == "recorded"

    # Round 2 approves on head2 (a.py fixed, b.py untouched) and mentions CONTEST for both F1 and carried F2.
    head_state["sha"] = head2
    r2_reply = _p2_reply(
        [],
        correctness="correct",
        explanation="F1 resolved.\nCONTEST F1: check label\nCONTEST F2: carried P2 must not match",
    )
    write_task(
        tasks, task_id="rev-r2", worktree_base_sha=head2, reply=r2_reply, review_profile="code", pr=42,
        started_at="2026-09-23T12:10:00.000001+00:00",
    )
    r2 = recorder.record("rev-r2", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert r2["verdict"] == "APPROVED"
    assert r2["outcome_contests"] == "stored against rev-r1: F1; unmatched: F2"
    assert r2["finding_resolutions"] == "stored against rev-r1: F1=confirmed"

    # Readback keeps F2 carried and pending (never falsely refuted by the untouched b.py diff).
    readback = recorder.read_verdict("rev-r1", pr_number=42, task_root=tasks)
    by_id = {item["finding_id"]: item for item in readback["findings"]}
    assert by_id["F1"]["outcome"] == "contested" and by_id["F1"]["source"] == "contested_label"
    assert by_id["F2"]["carried"] is True
    assert by_id["F2"]["outcome"] == "pending" and by_id["F2"]["source"] == "none"


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_routine_review_with_security_keyword_finding_id_stays_public_not_withheld(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: _security_sensitive searches unmasked findings[*].id in raw reply text and wrongly withholds
    an ordinary non-security review whose finding ID contains SECURITY_VERDICT (#2540 F8)."""
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    sec_kw_p2 = {
        **_p2_finding("SECURITY_VERDICT:docs", priority="P2", path="lu_machinery/common/helper.py"),
        "title": "Minor docs mismatch",
        "body": "Medium-severity defect body.",
    }
    reply = _p2_reply(
        [sec_kw_p2],
        correctness="correct",
        explanation="Carry non-security P2 outside security paths.",
    )
    escaped_reply = reply.replace("SECURITY_VERDICT:docs", "\\u0053ECURITY_VERDICT:docs")
    indented_reply = "    " + json.dumps(json.loads(reply), indent=2)
    fenced_reply = f"```json\n{json.dumps(json.loads(reply), indent=2)}\n```"
    for variant in (reply, escaped_reply, indented_reply, fenced_reply):
        signals = recorder._security_signals(variant)
        assert (signals.open, signals.declarations, signals.security_findings) == (False, 0, ())
        assert recorder._security_sensitive(task={"review_profile": "code"}, reply=variant, pr={}) is False

    write_task(tasks, reply=reply, review_profile="code", pr=42)
    result = recorder.record("review-one", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED"
    assert result["residuals"] == ["SECURITY_VERDICT:docs"]
    body = comments[0]["body"]
    assert "<details><summary>Reviewer's reply</summary>" in body
    assert "Withheld findings:" not in body
    assert "Medium-severity defect body." in body
    assert "Residuals: SECURITY_VERDICT:docs (P2)\n" in body
    assert sweep.lookup_verdict(comments, SHA, "fleet").state == "APPROVED"

    # Negative controls: prose declaration, unstructured JSON, and security-category findings still withhold.
    quoted_prose = f"VERDICT: APPROVE\n\n> SECURITY_VERDICT: FAIL\n\n{fenced_reply}\n"
    assert recorder._security_sensitive(task={"review_profile": "code"}, reply=quoted_prose, pr={}) is True
    unstructured = json.dumps({"findings": [{"id": "SECURITY_VERDICT:docs"}]})
    assert recorder._security_sensitive(task={"review_profile": "code"}, reply=unstructured, pr={}) is True
    real_sec = _p2_reply([{**sec_kw_p2, "category": "security"}], correctness="incorrect", explanation="Sec bug.")
    assert recorder._security_sensitive(task={"review_profile": "code"}, reply=real_sec, pr={}) is True


def _cast2r_reply() -> str:
    """Invented copy of the lead12-cast2r reply (no private words): incorrect with two P2 README notes."""
    return _p2_reply(
        [
            {
                **_p2_finding(
                    "legacy-leda-lessons",
                    priority="P2",
                    category="docs",
                    path="README.md",
                ),
                "title": "Legacy Leda links remain in README",
                "location": {"path": "README.md", "start_line": 18, "end_line": 22, "claim_type": "present"},
                "why_wrong": "The README still points readers to retired Leda lesson files.",
                "smallest_fix": "Replace the retired links with the current module paths.",
            },
            {
                **_p2_finding(
                    "missing-cast-reference-samples",
                    priority="P2",
                    category="docs",
                    path="README.md",
                ),
                "title": "Missing cast reference samples",
                "location": {"path": "README.md", "start_line": 44, "end_line": 44, "claim_type": "missing"},
                "why_wrong": "The cast section names the format without showing a concrete example.",
                "smallest_fix": "Add one short sample snippet under the cast section.",
            },
        ],
        correctness="incorrect",
        explanation="Two non-blocking documentation P2 notes remain in README.md.",
    )


def _setup_open_notes_settlement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Wire recorder + verdict_record + isolated Fleet Comms plane recording exact event order."""
    from types import SimpleNamespace

    from lu_machinery.dispatcher import ownership, store, verdict_record
    from lu_machinery.fleet_comms import authority, peer_relay

    tasks, comments, calls = _setup_p2_carry_record(monkeypatch, tmp_path)
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: facts_for({"anthropic"}))
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr("lu_machinery.common.task_store_paths.tasks_dir", lambda: tasks)
    monkeypatch.setattr(verdict_record.git, "resolve_repo", lambda _repo: (tmp_path / "repo", {}))
    (tmp_path / "repo").mkdir(exist_ok=True)
    monkeypatch.setattr(recorder, "_repo_root", lambda: tmp_path / "repo")
    monkeypatch.setattr(peer_relay, "_ledger_owner", lambda *_pr: None)

    events: list[str] = []
    mail: list[dict[str, object]] = []
    seen_keys: dict[str, str] = {}
    plane_state = {"down": False, "fail_post": False}

    orig_post = recorder._post_verdict

    def traced_post(*args, **kwargs):
        if plane_state["fail_post"]:
            raise recorder.RecordError("simulated post failure after open-notes notice")
        events.append("comment")
        return orig_post(*args, **kwargs)

    def traced_status(**fields):
        events.append("status")
        calls["statuses"] += 1

    class FakeAuthority:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def publish_message(self, *, sender, body, recipients, idempotency_key, provenance):
            if plane_state["down"]:
                raise authority.AuthorityServiceError("plane_down")
            if idempotency_key in seen_keys:
                return SimpleNamespace(message_id=seen_keys[idempotency_key])
            msg_id = f"msg-{len(mail) + 1}"
            seen_keys[idempotency_key] = msg_id
            events.append("message")
            mail.append({
                "sender": sender,
                "recipients": list(recipients),
                "body": body,
                "idempotency_key": idempotency_key,
                "message_id": msg_id,
            })
            return SimpleNamespace(message_id=msg_id)

    monkeypatch.setattr(recorder, "_post_verdict", traced_post)
    monkeypatch.setattr(recorder, "post_commit_status", traced_status)
    monkeypatch.setattr(authority, "open_authority_service", lambda *_a, **_k: FakeAuthority())

    def write_seat(task_id: str, status: str, **extra: object) -> None:
        store.replace(
            {
                "schema_version": 2,
                "task_id": task_id,
                "run_nonce": f"nonce-{task_id}",
                "mode": "workspace-write",
                "status": status,
                "owner": task_id,
                "deputy": "claude-cto",
                **extra,
            },
            tasks / f"{task_id}.json",
        )

    def write_review(task_id: str = "lead12-cast2r", *, reply: str, **extra: object) -> dict[str, object]:
        fields: dict[str, object] = {
            "schema_version": 2,
            "run_nonce": f"nonce-{task_id}",
            "mode": "read-only",
            "review_branch": BRANCH,
            "require_review_verdict": True,
            "review_mode": "cross_family",
            "review_profile": "code",
            "pr": 42,
            "parent_task_id": "author-task",
            "owner": task_id,
            "deputy": "lead-seat",
            "result_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest(),
            **extra,
        }
        write_task(tasks, task_id=task_id, reply=reply, **fields)
        return json.loads((tasks / f"{task_id}.json").read_text(encoding="utf-8"))

    write_seat("author-task", "running", deputy="lead-seat")
    write_seat("lead-seat", "running")
    return SimpleNamespace(
        tasks=tasks,
        comments=comments,
        calls=calls,
        events=events,
        mail=mail,
        plane=plane_state,
        write_seat=write_seat,
        write_review=write_review,
        verdict_record=verdict_record,
    )


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_approved_with_open_notes_posts_summary_line_and_notifies_author_before_publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (AC-01): an approval carrying P2 notes hides them at the bottom of the comment and publishes to
    the merge queue before the author receives one message with the full notes."""
    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    record = env.write_review("lead12-cast2r", reply=_cast2r_reply())
    env.verdict_record.mark(record)
    (env.tasks / "lead12-cast2r.json").write_text(json.dumps(record), encoding="utf-8")

    env.verdict_record.settle(record)

    assert env.events == ["message", "comment", "status"]
    assert len(env.mail) == 1
    msg = env.mail[0]
    assert msg["recipients"] == ["author-task"]
    msg_body = str(msg["body"])
    for expected in (
        "legacy-leda-lessons",
        "Legacy Leda links remain in README",
        "README.md:18-22",
        "The README still points readers to retired Leda lesson files.",
        "Replace the retired links with the current module paths.",
        "missing-cast-reference-samples",
        "Missing cast reference samples",
        "README.md:44",
        "The cast section names the format without showing a concrete example.",
        "Add one short sample snippet under the cast section.",
    ):
        assert expected in msg_body

    [comment] = env.comments
    after_reply = comment["body"].partition("\n\n</details>\n\n")[2].splitlines()
    open_notes_line = after_reply[0]
    assert open_notes_line.startswith("Approved with 2 open notes (P2, not blocking): ")
    assert "legacy-leda-lessons" in open_notes_line and "Legacy Leda links remain in README" in open_notes_line
    assert "missing-cast-reference-samples" in open_notes_line and "Missing cast reference samples" in open_notes_line
    assert open_notes_line.endswith("Fix them now or give each an owner.")
    assert "Residuals: legacy-leda-lessons (P2), missing-cast-reference-samples (P2)\n" in comment["body"]
    assert recorder._published_reply(comment) == _cast2r_reply()
    assert sweep.lookup_verdict(env.comments, SHA, "fleet").state == "APPROVED"

    saved = json.loads((env.tasks / "lead12-cast2r.json").read_text(encoding="utf-8"))
    assert saved["verdict_record"]["state"] == "recorded"
    assert saved["verdict_record"]["told"] == msg["message_id"]

    # Withheld (security-sensitive) review keeps its count-only line in the comment while messaging full notes.
    env_sec = _setup_open_notes_settlement(monkeypatch, tmp_path / "sec")
    monkeypatch.setattr(
        recorder,
        "pr_review_facts",
        lambda *_a, **_k: facts_for({"anthropic"}, changed_paths=("lu_machinery/review/record_cf_verdict.py",)),
    )
    sec_reply = _p2_reply(
        json.loads(_cast2r_reply())["findings"],
        correctness="incorrect",
        explanation=f"{recorder.SECURITY_ATTESTATION}\nTwo non-blocking README notes.",
    )
    sec_rec = env_sec.write_review("lead12-cast2r-sec", reply=sec_reply, review_risk="critical")
    env_sec.verdict_record.mark(sec_rec)
    (env_sec.tasks / "lead12-cast2r-sec.json").write_text(json.dumps(sec_rec), encoding="utf-8")
    env_sec.verdict_record.settle(sec_rec)

    assert env_sec.events == ["message", "comment", "status"]
    sec_body = env_sec.comments[0]["body"]
    assert "Withheld findings: 2\nFindings are held privately.\n" in sec_body
    assert "Approved with " not in sec_body
    assert "Legacy Leda links" not in sec_body
    assert sweep.lookup_verdict(env_sec.comments, SHA, "fleet").state == "APPROVED"
    assert len(env_sec.mail) == 1 and "legacy-leda-lessons" in str(env_sec.mail[0]["body"])


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_approved_without_open_notes_comment_is_byte_for_byte_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (AC-02): a clean approval with zero open notes alters the comment body or adds an open-notes line."""
    clean_reply = _p2_reply([], correctness="correct", explanation="No findings.")
    started = "2026-09-23T12:00:00.000001+00:00"
    expected = (
        "### Cross-family review\n"
        f"head: {SHA}\n"
        "Reviewer family: openai\n"
        "VERDICT: APPROVED\n"
        "Reviewer model: gpt-6.2-sol\n"
        "Review score: absent\n"
        "Authored by: claude-opus-5-5\n"
        "Task id: review-clean\n"
        "\n"
        "<details><summary>Reviewer's reply</summary>\n\n"
        f"{clean_reply}\n\n"
        "</details>\n\n"
        f"<!-- cf-verdict v1 sha={SHA} task=review-clean started={started} verdict=APPROVED "
        "model=gpt-6.2-sol family=openai -->"
    )
    actual = recorder.build_comment(
        sha=SHA,
        task_id="review-clean",
        started=started,
        verdict="APPROVED",
        model="gpt-6.2-sol",
        family="openai",
        reply=clean_reply,
        author_models=("claude-opus-5-5",),
        residuals=(),
    )
    assert actual == expected

    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    rec = env.write_review("review-clean", reply=clean_reply)
    env.verdict_record.mark(rec)
    (env.tasks / "review-clean.json").write_text(json.dumps(rec), encoding="utf-8")
    env.verdict_record.settle(rec)
    expected_settled = expected.replace(
        "Reviewer model: gpt-6.2-sol\n", "Reviewer model: gpt-6.2-sol\nReviewer effort: unknown\n",
    ).replace("family=openai -->", "family=openai effort=unknown -->")
    assert env.comments[0]["body"] == expected_settled
    assert env.events == ["comment", "status", "message"]
    assert len(env.mail) == 1
    assert env.mail[0]["body"] == f"Review review-clean, PR #42: APPROVED is recorded at {SHA}."


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_all_comment_readers_accept_old_and_new_open_notes_comments_and_reject_tampered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (AC-03): carry, budget, keeper, lineage, publication ledger, credits sync, or republish_withheld
    rejects either legacy comments or new open-notes comments, or parse_marker admits forged/misplaced lines."""
    from lu_machinery.credits import sync as credits_sync
    from lu_machinery.orchestration import merge_queue_keeper as keeper

    started = "2026-09-23T12:00:00.000001+00:00"
    reply = _cast2r_reply()
    residuals = (("legacy-leda-lessons", "P2"), ("missing-cast-reference-samples", "P2"))
    titles = {
        "legacy-leda-lessons": "Authorship: author model Review mode: typo",
        "missing-cast-reference-samples": "Missing cast reference samples",
    }
    new_body = recorder.build_comment(
        sha=SHA, task_id="lead12-cast2r", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=reply,
        author_models=("claude-opus-5-5",), residuals=residuals, residual_titles=titles,
    )
    old_body = recorder.build_comment(
        sha=SHA, task_id="lead12-cast2r", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=reply,
        author_models=("claude-opus-5-5",), residuals=residuals, include_open_notes=False,
    )
    # 1-note singular and 10-note multi-digit forms also parse cleanly.
    one_body = recorder.build_comment(
        sha=SHA, task_id="lead12-one", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=reply,
        author_models=("claude-opus-5-5",), residuals=(("F1", "P2"),), residual_titles={"F1": "Single note"},
    )
    ten_residuals = tuple((f"F{i}", "P2") for i in range(1, 11))
    ten_body = recorder.build_comment(
        sha=SHA, task_id="lead12-ten", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=reply,
        author_models=("claude-opus-5-5",), residuals=ten_residuals,
    )
    withheld = recorder.build_comment(
        sha=SHA, task_id="lead12-cast2r", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply="", withheld_findings=2,
        author_models=("claude-opus-5-5",), residuals=residuals,
    )
    carried_sha = "c" * 40
    carried_new = recorder.build_comment(
        sha=carried_sha, task_id="lead12-cast2r", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=reply, carried_from=SHA,
        author_models=("claude-opus-5-5",), residuals=residuals, residual_titles=titles,
    )

    def mk_comment(body: str, cid: int = 1) -> dict[str, object]:
        return {
            "id": cid,
            "body": body,
            "user": {"login": "fleet"},
            "author_association": "OWNER",
            "created_at": "2026-09-23T12:05:00Z",
            "updated_at": "2026-09-23T12:05:00Z",
        }

    for label, body, target_sha in (
        ("new-public", new_body, SHA),
        ("old-public", old_body, SHA),
        ("new-one", one_body, SHA),
        ("new-ten", ten_body, SHA),
        ("withheld", withheld, SHA),
        ("new-carried", carried_new, carried_sha),
    ):
        comment = mk_comment(body)
        marker = sweep.parse_marker(body)
        assert marker is not None and marker["verdict"] == "APPROVED", label
        assert sweep.lookup_verdict([comment], target_sha, "fleet").state == "APPROVED", label
        assert keeper._ever_approved([comment], "fleet") is True, label
        assert keeper._recorded_approval_for_head([comment], target_sha, "fleet") is True, label
        assert keeper._prior_approved_heads([comment], "f" * 40, "fleet") == [target_sha], label
        if target_sha == SHA:
            assert recorder.review_round_of([comment], "fleet", "f" * 40) == 2, label
            assert recorder.require_review_round_within_budget([comment], "f" * 40, "fleet", budget=2, pr=42) == {}, label
            pub, reason = recorder.publication_of(REPOSITORY, 42, comment)
            assert pub is not None and reason == "", label
        else:
            assert recorder.review_comments([comment]) == [], label
        parsed_credit = credits_sync._parse_review_comment(comment)
        assert parsed_credit is not None and parsed_credit["verdict"] == "APPROVED", label

    # republish_withheld posts from a withheld comment and returns existing on an already-public legacy comment.
    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    monkeypatch.setattr(
        recorder,
        "pr_review_facts",
        lambda *_a, **_k: facts_for({"anthropic"}, changed_paths=("lu_machinery/review/record_cf_verdict.py",)),
    )
    sec_reply = _p2_reply(
        json.loads(reply)["findings"],
        correctness="incorrect",
        explanation=f"{recorder.SECURITY_ATTESTATION}\nTwo README notes.",
    )
    env.write_review("lead12-cast2r", reply=sec_reply, review_risk="critical")
    env.comments[:] = [mk_comment(withheld, cid=10)]
    repub = recorder.republish_withheld("lead12-cast2r", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "locks")
    assert repub["comment"] == "posted"

    legacy_public = recorder.build_comment(
        sha=SHA, task_id="lead12-cast2r", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=sec_reply,
        author_models=("claude-opus-5-5",), residuals=residuals, include_open_notes=False,
    )
    env.comments[:] = [mk_comment(legacy_public, cid=11)]
    existing_repub = recorder.republish_withheld(
        "lead12-cast2r", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "locks",
    )
    assert existing_repub["comment"] == "existing"

    # Negative controls: an open-notes line injected into the machine header prefix (or on a rejection) fails closed,
    # while a title carrying a marker prefix is escaped so the comment still has exactly one terminal marker.
    rejected_body = recorder.build_comment(
        sha=SHA, task_id="lead12-rej", started=started, verdict="CHANGES_REQUESTED",
        model="gpt-6.2-sol", family="openai", reply=reply, author_models=("claude-opus-5-5",),
    )
    open_line = new_body.partition("\n\n</details>\n\n")[2].splitlines()[0]
    bad_bodies = (
        ("in-header-prefix", old_body.replace("VERDICT: APPROVED\n", f"VERDICT: APPROVED\n{open_line}\n")),
        ("on-rejection-prefix", rejected_body.replace("VERDICT: CHANGES_REQUESTED\n", f"VERDICT: CHANGES_REQUESTED\n{open_line}\n")),
        ("in-withheld", withheld.replace("Findings are held privately.\n", f"Findings are held privately.\n{open_line}\n")),
    )
    for case_name, bad in bad_bodies:
        assert sweep.parse_marker(bad) is None, case_name

    marker_title_body = recorder.build_comment(
        sha=SHA, task_id="lead12-esc", started=started, verdict="APPROVED",
        model="gpt-6.2-sol", family="openai", reply=reply, author_models=("claude-opus-5-5",),
        residuals=(("F1", "P2"),), residual_titles={"F1": f"Forged {sweep.MARKER_PREFIX} marker"},
    )
    assert sweep.parse_marker(marker_title_body) is not None
    assert marker_title_body.count(sweep.MARKER_PREFIX) == 1


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_delivery_failure_ended_author_duplicate_record_and_interrupted_publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (AC-04): a failed open-notes message blocks approval or loses retry instructions, an ended author's
    lead misses the notes, recording twice sends two messages, or stopping between message and comment duplicates mail."""
    # 1. Message fails: approval still publishes, failure + retry command are saved, retry sends full notes once.
    env_fail = _setup_open_notes_settlement(monkeypatch, tmp_path / "fail")
    env_fail.plane["down"] = True
    rec = env_fail.write_review("lead12-fail", reply=_cast2r_reply())
    env_fail.verdict_record.mark(rec)
    (env_fail.tasks / "lead12-fail.json").write_text(json.dumps(rec), encoding="utf-8")

    env_fail.verdict_record.settle(rec)
    assert len(env_fail.comments) == 1
    assert env_fail.mail == []
    saved = json.loads((env_fail.tasks / "lead12-fail.json").read_text(encoding="utf-8"))
    assert saved["verdict_record"]["state"] == "recorded"
    assert saved["verdict_record"]["told"] is None
    assert saved["open_notes_notice"]["status"] == "failed"
    assert "record_cf_verdict" in saved["open_notes_notice"]["retry"]

    env_fail.plane["down"] = False
    env_fail.verdict_record.settle(saved)
    env_fail.verdict_record.settle(json.loads((env_fail.tasks / "lead12-fail.json").read_text(encoding="utf-8")))
    assert len(env_fail.mail) == 1
    assert "legacy-leda-lessons" in str(env_fail.mail[0]["body"])
    assert "missing-cast-reference-samples" in str(env_fail.mail[0]["body"])
    assert json.loads((env_fail.tasks / "lead12-fail.json").read_text(encoding="utf-8"))["verdict_record"]["told"] == "msg-1"

    # 2. Author ended: its live lead receives the full notes.
    env_ended = _setup_open_notes_settlement(monkeypatch, tmp_path / "ended")
    env_ended.write_seat("author-task", "done", deputy="lead-seat", owner="lead-seat")
    rec_ended = env_ended.write_review("lead12-ended", reply=_cast2r_reply())
    env_ended.verdict_record.mark(rec_ended)
    (env_ended.tasks / "lead12-ended.json").write_text(json.dumps(rec_ended), encoding="utf-8")

    env_ended.verdict_record.settle(rec_ended)
    assert len(env_ended.mail) == 1
    assert env_ended.mail[0]["recipients"] == ["lead-seat"]
    assert "legacy-leda-lessons" in str(env_ended.mail[0]["body"])

    # 3. Recorded twice: second record() and second settle() post no second comment and send no second message.
    second = recorder.record("lead12-ended", pr_number=42, task_root=env_ended.tasks, lock_root=tmp_path / "ended/locks")
    assert second["comment"] == "existing"
    env_ended.verdict_record.settle(json.loads((env_ended.tasks / "lead12-ended.json").read_text(encoding="utf-8")))
    assert len(env_ended.comments) == 1 and len(env_ended.mail) == 1

    # 4. Stopped between message and approval: message sent before post failure, retry publishes without duplicate mail.
    env_split = _setup_open_notes_settlement(monkeypatch, tmp_path / "split")
    env_split.plane["fail_post"] = True
    env_split.write_review("lead12-split", reply=_cast2r_reply())
    with pytest.raises(RecordError, match="simulated post failure"):
        recorder.record("lead12-split", pr_number=42, task_root=env_split.tasks, lock_root=tmp_path / "split/locks")
    assert len(env_split.mail) == 1 and env_split.comments == []
    split_saved = json.loads((env_split.tasks / "lead12-split.json").read_text(encoding="utf-8"))
    assert split_saved["open_notes_notice"]["status"] == "sent"

    env_split.plane["fail_post"] = False
    retried = recorder.record("lead12-split", pr_number=42, task_root=env_split.tasks, lock_root=tmp_path / "split/locks")
    assert retried["verdict"] == "APPROVED" and retried["comment"] == "posted"
    assert len(env_split.comments) == 1 and len(env_split.mail) == 1


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_remain_due_after_commit_status_failure_and_deliver_on_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (open-notes-status-failure): when Fleet Comms fails pre-publish and GitHub rejects the commit
    status after accepting the approval comment, saving the status-warning message ID as told drops hourly open-note
    retries while open_notes_notice is still failed."""
    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    monkeypatch.setattr(recorder, "post_commit_status", lambda **_f: (_ for _ in ()).throw(RuntimeError("HTTP 502")))
    # Fail pre-publish send and fail any in-settlement retry; allow only the status-warning send first.
    send_attempts = {"count": 0, "allow_warning_only": True}
    orig_open = __import__("lu_machinery.fleet_comms.authority", fromlist=["open_authority_service"]).open_authority_service

    class FlakyAuthority:
        def __enter__(self):
            self._inner = orig_open().__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def publish_message(self, **kwargs):
            from lu_machinery.fleet_comms.authority import AuthorityServiceError

            send_attempts["count"] += 1
            if send_attempts["allow_warning_only"] and "legacy-leda-lessons" in kwargs["body"]:
                raise AuthorityServiceError("plane_down_for_notes")
            return self._inner.publish_message(**kwargs)

    from lu_machinery.fleet_comms import authority

    monkeypatch.setattr(authority, "open_authority_service", lambda *_a, **_k: FlakyAuthority())
    rec = env.write_review("lead12-status-fail", reply=_cast2r_reply())
    env.verdict_record.mark(rec)
    (env.tasks / "lead12-status-fail.json").write_text(json.dumps(rec), encoding="utf-8")

    env.verdict_record.settle(rec)
    saved = json.loads((env.tasks / "lead12-status-fail.json").read_text(encoding="utf-8"))
    assert len(env.comments) == 1
    assert saved["verdict_record"]["state"] == "refused"
    assert saved["verdict_record"]["told"] is not None
    assert saved["open_notes_notice"]["status"] == "failed"
    assert env.verdict_record.due(saved) is True

    # Once Fleet Comms recovers, hourly cleanup retries settle() and delivers the full notes once.
    send_attempts["allow_warning_only"] = False
    env.verdict_record.settle(saved)
    after = json.loads((env.tasks / "lead12-status-fail.json").read_text(encoding="utf-8"))
    assert after["open_notes_notice"]["status"] == "sent"
    assert env.verdict_record.due(after) is False
    notes_messages = [m for m in env.mail if "legacy-leda-lessons" in str(m["body"])]
    assert len(notes_messages) == 1


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_crash_before_receipt_write_reconciles_across_author_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (open-notes-crash-handoff): crashing after Fleet Comms commits the open-notes message and before
    writing open_notes_notice, followed by author handoff to its lead, changes the idempotency key and sends a
    duplicate message to the lead."""
    from lu_machinery.fleet_comms import authority

    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    plane_root = tmp_path / "real-plane"
    real_cls = authority.AuthorityService
    committed_calls: list[tuple[list[str], str]] = []

    class TrackingPlane(real_cls):
        def publish_message(self, **kwargs):
            msg = super().publish_message(**kwargs)
            committed_calls.append((list(kwargs["recipients"]), msg.message_id))
            return msg

    monkeypatch.setattr(authority, "open_authority_service", lambda *_a, **_k: TrackingPlane(root=plane_root))
    rec = env.write_review("lead12-crash", reply=_cast2r_reply())
    notes = recorder._open_note_findings(_cast2r_reply(), carry_p2=True)

    # Simulate a crash right after Fleet Comms commits, before _notice_store writes open_notes_notice.
    orig_store = env.verdict_record._notice_store

    class CrashBeforeReceiptSave(BaseException):
        pass

    def crash_on_write(task_root, task_id, task, outcome=None):
        if outcome is not None:
            raise CrashBeforeReceiptSave("killed before saving open_notes_notice")
        return orig_store(task_root, task_id, task, outcome)

    monkeypatch.setattr(env.verdict_record, "_notice_store", crash_on_write)
    with pytest.raises(CrashBeforeReceiptSave):
        env.verdict_record.notify_open_notes(
            rec, task_id="lead12-crash", task_root=env.tasks, pr=42, head=SHA, notes=notes, reviewed_head=SHA,
        )
    assert len(committed_calls) == 1
    orig_recipient, orig_mid = committed_calls[0]
    assert orig_recipient == ["author-task"]

    # Author task ends and hands off to lead-seat before retry.
    monkeypatch.setattr(env.verdict_record, "_notice_store", orig_store)
    env.write_seat("author-task", "done", deputy="lead-seat", owner="lead-seat")
    reconciled = env.verdict_record.notify_open_notes(
        rec, task_id="lead12-crash", task_root=env.tasks, pr=42, head=SHA, notes=notes, reviewed_head=SHA,
    )
    assert reconciled["status"] == "sent"
    assert reconciled["message_id"] == orig_mid
    assert reconciled["recipient"] == "author-task"
    assert len(committed_calls) == 1
    with TrackingPlane(root=plane_root) as svc:
        count = svc._conn.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0]
    assert count == 1


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_reads_and_saves_receipt_on_archived_review_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (open-notes-archived-receipt): notify_open_notes checks only the hot task directory, so rerunning
    record_cf_verdict on an archived review ignores a saved sent receipt (sending duplicate mail after owner change)
    and fails to persist a delivery failure on an archived task."""
    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    env.write_review("lead12-arch", reply=_cast2r_reply())
    first = recorder.record("lead12-arch", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "locks")
    assert first["verdict"] == "APPROVED" and len(env.mail) == 1

    # Archive the finished review record and reply, then hand the author off to its lead.
    archive_dir = env.tasks / "archive"
    archive_dir.mkdir(exist_ok=True)
    for ext in (".json", ".result"):
        (env.tasks / f"lead12-arch{ext}").rename(archive_dir / f"lead12-arch{ext}")
    env.write_seat("author-task", "done", deputy="lead-seat", owner="lead-seat")

    rerun = recorder.record("lead12-arch", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "locks")
    assert rerun["comment"] == "existing"
    assert rerun["open_notes_notice"]["status"] == "sent"
    assert len(env.mail) == 1

    # Also verify a failed send on an archived review without a prior receipt persists status=failed into archive/.
    env_fail = _setup_open_notes_settlement(monkeypatch, tmp_path / "arch-fail")
    env_fail.write_review("lead12-arch-fail", reply=_cast2r_reply())
    arch2 = env_fail.tasks / "archive"
    arch2.mkdir(exist_ok=True)
    for ext in (".json", ".result"):
        (env_fail.tasks / f"lead12-arch-fail{ext}").rename(arch2 / f"lead12-arch-fail{ext}")
    env_fail.plane["down"] = True
    failed_res = recorder.record(
        "lead12-arch-fail", pr_number=42, task_root=env_fail.tasks, lock_root=tmp_path / "arch-fail/locks",
    )
    assert failed_res["verdict"] == "APPROVED" and failed_res["open_notes_notice"]["status"] == "failed"
    archived_saved = json.loads((arch2 / "lead12-arch-fail.json").read_text(encoding="utf-8"))
    assert archived_saved["open_notes_notice"]["status"] == "failed"
    # Archived tasks are not enumerated by hourly hot-store cleanup, so retry names only the manual command.
    assert "hourly" not in archived_saved["open_notes_notice"]["retry"]
    assert "record_cf_verdict" in archived_saved["open_notes_notice"]["retry"]


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_archive_move_between_lookup_and_lock_still_persists_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (open-notes-archived-receipt): checking path.is_file() after releasing task_archive_lock drops
    a failed notice when archiving moves the task record at that boundary."""
    from contextlib import contextmanager

    from lu_machinery.orchestration import task_record_store

    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    env.write_review("lead12-race", reply=_cast2r_reply())
    env.plane["down"] = True

    orig_lock = task_record_store.task_archive_lock
    moved = {"done": False}
    archive_dir = env.tasks / "archive"

    @contextmanager
    def move_on_first_exit(tasks_dir: Path, *, moving: bool = False):
        with orig_lock(tasks_dir, moving=moving):
            yield
        if (not moved["done"] and env.calls["posts"] == 0 and tasks_dir == env.tasks
                and (env.tasks / "lead12-race.json").is_file()):
            # Simulate archiver moving the task immediately after the initial lookup releases the archive lock.
            moved["done"] = True
            archive_dir.mkdir(exist_ok=True)
            for ext in (".json", ".result"):
                (env.tasks / f"lead12-race{ext}").rename(archive_dir / f"lead12-race{ext}")

    # Trigger move only during _notice_store's write lookup (not _task's initial read).
    orig_notice = env.verdict_record._notice_store

    def wrapped_notice(task_root, task_id, task, outcome=None):
        if outcome is not None:
            with monkeypatch.context() as mp:
                mp.setattr(task_record_store, "task_archive_lock", move_on_first_exit)
                return orig_notice(task_root, task_id, task, outcome)
        return orig_notice(task_root, task_id, task, outcome)

    monkeypatch.setattr(env.verdict_record, "_notice_store", wrapped_notice)
    res = recorder.record("lead12-race", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "locks")
    assert res["verdict"] == "APPROVED" and res["open_notes_notice"]["status"] == "failed"
    assert moved["done"] is True
    archived = json.loads((archive_dir / "lead12-race.json").read_text(encoding="utf-8"))
    assert archived["open_notes_notice"]["status"] == "failed"
    assert archived["open_notes_notice"]["published"] is True


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_manual_rerun_after_automatic_refusal_authorizes_hourly_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (open-notes-manual-retry-receipt): when automatic settlement fails comment posting (saving a
    refusal without an approval receipt) and a manual rerun publishes the approval while Fleet Comms is down, hourly
    cleanup declines to retry because the stale refusal lacks an approval receipt."""
    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    rec = env.write_review("lead12-manual-retry", reply=_cast2r_reply())
    env.verdict_record.mark(rec)
    (env.tasks / "lead12-manual-retry.json").write_text(json.dumps(rec), encoding="utf-8")

    # 1. Automatic settlement fails both Fleet Comms and GitHub post -> saves stale refusal with no approval receipt.
    env.plane["down"] = True
    env.plane["fail_post"] = True
    env.verdict_record.settle(rec)
    # Deliver the refusal notice so told is non-None (just like when Fleet Comms is transiently up for refusal mail).
    env.plane["down"] = False
    env.verdict_record.settle(json.loads((env.tasks / "lead12-manual-retry.json").read_text(encoding="utf-8")))
    after_refusal = json.loads((env.tasks / "lead12-manual-retry.json").read_text(encoding="utf-8"))
    assert after_refusal["verdict_record"]["state"] == "refused"
    assert after_refusal["verdict_record"]["told"] is not None
    assert env.comments == []
    # Unpublished approval must not stay due for open-notes retry.
    assert env.verdict_record.due(after_refusal) is False

    # 2. Manual rerun publishes the approval while Fleet Comms is down again.
    env.plane["fail_post"] = False
    env.plane["down"] = True
    manual = recorder.record("lead12-manual-retry", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "locks")
    assert manual["verdict"] == "APPROVED" and manual["comment"] == "posted"
    assert manual["open_notes_notice"]["status"] == "failed"
    assert manual["open_notes_notice"]["published"] is True

    # 3. Fleet Comms recovers -> hourly settle() retries and delivers the full notes once.
    env.plane["down"] = False
    saved = json.loads((env.tasks / "lead12-manual-retry.json").read_text(encoding="utf-8"))
    assert env.verdict_record.due(saved) is True
    env.verdict_record.settle(saved)
    final = json.loads((env.tasks / "lead12-manual-retry.json").read_text(encoding="utf-8"))
    assert final["open_notes_notice"]["status"] == "sent"
    assert env.verdict_record.due(final) is False
    notes_mail = [m for m in env.mail if "legacy-leda-lessons" in str(m["body"])]
    assert len(notes_mail) == 1


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_routes_to_live_attributed_author_when_coordinator_ordered_review(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (open-notes-author-routing): when a live coordinator dispatches a review of another live task's
    PR with no ownership-ledger handoff, _seat routes open notes to the coordinator instead of the attributed author."""
    env = _setup_open_notes_settlement(monkeypatch, tmp_path)
    env.write_seat("coord-turn", "running")
    env.write_seat("author-lead", "running")
    env.write_seat("older-author", "running", repository=REPOSITORY, worktree_branch=BRANCH, parent_task_id="author-lead", deputy="author-lead")
    env.write_seat("author-task", "running", repository=REPOSITORY, worktree_branch=BRANCH, parent_task_id="author-lead", deputy="author-lead")
    env.write_seat("unrelated-live", "running", repository=REPOSITORY, worktree_branch="codex/unrelated")

    base_facts = facts_for({"anthropic"})
    # facts.commits is newest-first (git rev-list order): author-task is latest, older-author is earlier.
    attributed_facts = recorder.BranchReviewFacts(
        **{
            **base_facts.__dict__,
            "commits": (
                recorder.CommitAttribution(
                    SHA, "anthropic", "task-record", task_id="author-task", record_task_id="author-task",
                    author_models=("claude-opus-5-5",), task_store_id="author-task",
                ),
                recorder.CommitAttribution(
                    "d" * 40, "anthropic", "task-record", task_id="older-author", record_task_id="older-author",
                    author_models=("claude-opus-5-5",), task_store_id="older-author",
                ),
            ),
        }
    )
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: attributed_facts)

    # 1. Latest authorized author receives the notes even though coord-turn ordered the review.
    rec = env.write_review("lead12-coord", reply=_cast2r_reply(), parent_task_id="coord-turn", deputy="coord-turn")
    env.verdict_record.mark(rec)
    (env.tasks / "lead12-coord.json").write_text(json.dumps(rec), encoding="utf-8")
    env.verdict_record.settle(rec)
    assert len(env.mail) == 1
    assert env.mail[0]["recipients"] == ["author-task"]

    # 2. An attributed task without a dispatcher-side PR/branch binding is refused (routes to coord-turn instead).
    env_unauth = _setup_open_notes_settlement(monkeypatch, tmp_path / "unauth-author")
    env_unauth.write_seat("coord-turn", "running")
    env_unauth.write_seat("unrelated-live", "running", repository=REPOSITORY, worktree_branch="codex/unrelated")
    unauth_facts = recorder.BranchReviewFacts(
        **{
            **base_facts.__dict__,
            "commits": (
                recorder.CommitAttribution(
                    SHA, "anthropic", "task-record", task_id="unrelated-live", record_task_id="unrelated-live",
                    author_models=("claude-opus-5-5",), task_store_id="unrelated-live",
                ),
            ),
        }
    )
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: unauth_facts)
    rec_unauth = env_unauth.write_review("lead12-unauth", reply=_cast2r_reply(), parent_task_id="coord-turn", deputy="coord-turn")
    env_unauth.verdict_record.mark(rec_unauth)
    (env_unauth.tasks / "lead12-unauth.json").write_text(json.dumps(rec_unauth), encoding="utf-8")
    env_unauth.verdict_record.settle(rec_unauth)
    assert len(env_unauth.mail) == 1
    assert env_unauth.mail[0]["recipients"] == ["coord-turn"]

    # 3. If Fleet Comms fails and author ends before hourly retry, retry routes to author-lead (not coord-turn).
    env2 = _setup_open_notes_settlement(monkeypatch, tmp_path / "ended-author")
    env2.write_seat("coord-turn", "running")
    env2.write_seat("author-lead", "running")
    env2.write_seat("author-task", "running", repository=REPOSITORY, worktree_branch=BRANCH, parent_task_id="author-lead", deputy="author-lead")
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: attributed_facts)
    env2.plane["down"] = True
    rec2 = env2.write_review("lead12-coord2", reply=_cast2r_reply(), parent_task_id="coord-turn", deputy="coord-turn")
    env2.verdict_record.mark(rec2)
    (env2.tasks / "lead12-coord2.json").write_text(json.dumps(rec2), encoding="utf-8")
    env2.verdict_record.settle(rec2)
    assert env2.mail == []

    env2.write_seat("author-task", "done", repository=REPOSITORY, worktree_branch=BRANCH, parent_task_id="author-lead", owner="author-lead", deputy="author-lead")
    env2.plane["down"] = False
    env2.verdict_record.settle(json.loads((env2.tasks / "lead12-coord2.json").read_text(encoding="utf-8")))
    assert len(env2.mail) == 1
    assert env2.mail[0]["recipients"] == ["author-lead"]


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_open_notes_interrupted_manual_rerun_preserves_published_and_retry_normalizes_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect classes (open-notes-manual-retry-receipt, open-notes-retry-payload, open-notes-archive-cleanup-discovery):
    an interrupted second manual rerun on an existing comment erases published=True, retrying from raw reply mismatches
    a checkout-normalized initial send, or a hot failed notice retains a stale hourly hint after archival."""
    from lu_machinery.fleet_comms import authority

    # 1. Interrupted second manual rerun on existing comment must never downgrade published=True to False.
    env = _setup_open_notes_settlement(monkeypatch, tmp_path / "manual-int")
    rec = env.write_review("lead12-int", reply=_cast2r_reply())
    env.verdict_record.mark(rec)
    (env.tasks / "lead12-int.json").write_text(json.dumps(rec), encoding="utf-8")
    env.plane["down"] = True
    env.plane["fail_post"] = True
    env.verdict_record.settle(rec)
    env.plane["down"] = False
    env.verdict_record.settle(json.loads((env.tasks / "lead12-int.json").read_text(encoding="utf-8")))

    env.plane["fail_post"] = False
    env.plane["down"] = True
    first_manual = recorder.record("lead12-int", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "manual-int/locks")
    assert first_manual["open_notes_notice"]["published"] is True
    assert "hourly" not in first_manual["open_notes_notice"]["retry"]

    class InterruptedBeforeMark(BaseException):
        pass

    monkeypatch.setattr(
        env.verdict_record, "mark_open_notes_published",
        lambda *_a, **_k: (_ for _ in ()).throw(InterruptedBeforeMark("killed between notify and mark")),
    )
    with pytest.raises(InterruptedBeforeMark):
        recorder.record("lead12-int", pr_number=42, task_root=env.tasks, lock_root=tmp_path / "manual-int/locks")
    after_int = json.loads((env.tasks / "lead12-int.json").read_text(encoding="utf-8"))
    assert after_int["open_notes_notice"]["published"] is True
    assert env.verdict_record.due(after_int) is True

    # 2. Retry after lost acknowledgment reconciles against a normalized initial send and never leaks raw checkout paths.
    env_p = _setup_open_notes_settlement(monkeypatch, tmp_path / "payload")
    plane_root = tmp_path / "payload/plane"
    real_cls = authority.AuthorityService
    sent_bodies: list[str] = []

    class RecordingPlane(real_cls):
        def publish_message(self, **kwargs):
            msg = super().publish_message(**kwargs)
            sent_bodies.append(str(kwargs["body"]))
            return msg

    monkeypatch.setattr(authority, "open_authority_service", lambda *_a, **_k: RecordingPlane(root=plane_root))
    fake_repo = tmp_path / "payload/repo"
    (fake_repo / "README.md").write_text("# sample\n", encoding="utf-8")
    monkeypatch.setattr(recorder, "_review_repository_root", lambda *_a, **_k: fake_repo)

    raw_findings = json.loads(_cast2r_reply())["findings"]
    abs_readme = str(fake_repo / "README.md")
    raw_findings[0]["why_wrong"] = f"Outdated link in {abs_readme}:18 (retired)"
    raw_reply = _p2_reply(raw_findings, correctness="incorrect", explanation="Two P2 notes.")
    rec_p = env_p.write_review("lead12-pay", reply=raw_reply, worktree_path=str(fake_repo))

    # First send runs via record() with repository_relative_reply, then loses its task-record write.
    orig_store = env_p.verdict_record._notice_store

    class LostAck(BaseException):
        pass

    def drop_write(task_root, task_id, task, outcome=None):
        if outcome is not None:
            raise LostAck("lost ack after commit")
        return orig_store(task_root, task_id, task, outcome)

    monkeypatch.setattr(env_p.verdict_record, "_notice_store", drop_write)
    with pytest.raises(LostAck):
        recorder.record("lead12-pay", pr_number=42, task_root=env_p.tasks, lock_root=tmp_path / "payload/locks")
    assert len(sent_bodies) == 1 and abs_readme not in sent_bodies[0] and "README.md:18" in sent_bodies[0]

    # Retry via _retry_open_notes must reconcile to that single committed message (0 new sends, 1 row in SQLite).
    monkeypatch.setattr(env_p.verdict_record, "_notice_store", orig_store)
    rec_p["open_notes_notice"] = {"status": "failed", "published": True, "pr": 42, "head": SHA}
    env_p.verdict_record._retry_open_notes(rec_p)
    assert rec_p["open_notes_notice"]["status"] == "sent"
    assert len(sent_bodies) == 1
    with RecordingPlane(root=plane_root) as svc:
        assert svc._conn.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0] == 1

    # And when the first send failed before commit, retry itself sends the normalized repository-relative citation.
    rec_p2 = env_p.write_review("lead12-pay2", reply=raw_reply, worktree_path=str(fake_repo))
    rec_p2["open_notes_notice"] = {"status": "failed", "published": True, "pr": 42, "head": SHA}
    (env_p.tasks / "lead12-pay2.json").write_text(json.dumps(rec_p2), encoding="utf-8")
    env_p.verdict_record._retry_open_notes(rec_p2)
    assert rec_p2["open_notes_notice"]["status"] == "sent"
    assert len(sent_bodies) == 2 and abs_readme not in sent_bodies[1] and "README.md:18" in sent_bodies[1]




