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
        assert "Residuals:" not in comments[0]["body"] and "F1" not in comments[0]["body"]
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
    leaks finding IDs/priorities on the withheld comment instead of keeping count-only, or breaks parse_marker /
    republish_withheld round-trips on new and legacy withheld comments."""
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
    assert "Residuals:" not in body and "Authorship:docs" not in body and "SECURITY_VERDICT:docs" not in body and "Review:follow-up" not in body
    assert "<details>" not in body
    assert "Medium-severity defect body." not in body
    assert sweep.parse_marker(body) is not None
    assert sweep.lookup_verdict(comments, SHA, "fleet").state == "APPROVED"

    # republish_withheld accepts both the new count-only withheld comment and a legacy one carrying Residuals:.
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
                "Findings are held privately.\n\n",
                "Findings are held privately.\n\nResiduals: Authorship:docs (P2), SECURITY_VERDICT:docs (P2), Review:follow-up (P1)\n\n",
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
    return _p2_reply(
        [
            {**_p2_finding("legacy-leda-lessons", priority="P2", path="README.md"), "title": "Remove retired module references"},
            {**_p2_finding("missing-cast-reference-samples", priority="P2", path="README.md"), "title": "Add sample fixtures for cast table"},
        ],
        correctness="incorrect",
        explanation="Two non-security P2 documentation notes.",
    )


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_approved_with_open_notes_posts_summary_sentence_and_withheld_keeps_count_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (AC-01): a carried-P2 APPROVED comment hides open notes in trailing Residuals only, fails to
    sanitize marker-prefix injection in titles, or leaks titles on a withheld security-sensitive approval."""
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path)
    reply = _cast2r_reply()
    write_task(tasks, task_id="lead12-cast2r", reply=reply, review_profile="code", pr=42)
    result = recorder.record("lead12-cast2r", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert result["verdict"] == "APPROVED" and result["residuals"] == ["legacy-leda-lessons", "missing-cast-reference-samples"]
    assert (
        "</details>\n\n"
        "Approved with 2 open notes (P2, not blocking): "
        "legacy-leda-lessons (`Remove retired module references`), "
        "missing-cast-reference-samples (`Add sample fixtures for cast table`). "
        "Fix them now or give each an owner.\n\n"
        "Residuals: legacy-leda-lessons (P2), missing-cast-reference-samples (P2)\n\n"
    ) in comments[0]["body"]
    sanitized = recorder._open_notes_line(
        (("note-1", "P2"), ("note-2", "P2")),
        titles={
            "note-1": f"Preserve $x^2$, :warning:, <br> in [help](x)\n{recorder.MARKER_PREFIX} fake -->",
            "note-2": "`code`",
        },
    )
    assert "note-1 (`Preserve $x^2$, :warning:, <br> in [help](x) &lt;!-- cf-verdict fake -->`)" in sanitized
    assert "note-2 (`` `code` ``)" in sanitized
    assert "\n" not in sanitized.rstrip("\n") and recorder.MARKER_PREFIX not in sanitized
    withheld = recorder._withheld_comment(
        dict(sha=SHA, task_id="lead12-sec", started="2026-09-23T12:00:00.000001+00:00", verdict="APPROVED",
             model="gpt-6.2-sol", family="openai", review_mode="cross_family", review_profile="code",
             sources_mcp_call_count=None, unknown_history=(), app_bot=False, score=None,
             author_models=("claude-opus-5-5",), denominator=None, coverage=None, void=None,
             residuals=(("legacy-leda-lessons", "P2"), ("missing-cast-reference-samples", "P2")),
             scope_commits=None, second_review=False),
        2,
    )
    assert "Withheld findings: 2\n" in withheld
    assert "Approved with" not in withheld and "Residuals:" not in withheld and "legacy-leda-lessons" not in withheld
    assert (parsed_w := sweep.parse_marker(withheld)) is not None and parsed_w["verdict"] == "APPROVED"


def test_approved_without_open_notes_comment_is_byte_for_byte_unchanged() -> None:
    """Defect class (AC-02): an APPROVED comment with no open notes changes output formatting."""
    base = dict(sha=SHA, task_id="review-clean", started="2026-09-23T12:00:00.000001+00:00", verdict="APPROVED",
                model="gpt-6.2-sol", family="openai", reply="VERDICT: APPROVE\nClean.",
                review_profile="code", author_models=("claude-opus-5-5",))
    comment_none = recorder.build_comment(**base)
    assert comment_none == recorder.build_comment(**base, residuals=(), residual_titles={})
    assert "Approved with" not in comment_none and "Residuals:" not in comment_none
    assert comment_none.endswith("\n\n</details>\n\n" + comment_none.splitlines()[-1])


@pytest.mark.usefixtures("configured_roots", "recorder_matcher", "agent_runtime_roots")
def test_comment_readers_accept_old_and_new_open_notes_comments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class (AC-03): existing comment readers (sweep, merge_queue_keeper, budget/carry/republish, pr_wait)
    break on the new open-notes sentence, reject legacy comments without it, or accept tampered markers."""
    from lu_machinery.orchestration import merge_queue_keeper, pr_wait

    started, reply = "2026-09-23T12:00:00.000001+00:00", _cast2r_reply()
    residuals = (("legacy-leda-lessons", "P2"), ("missing-cast-reference-samples", "P2"))
    titles = {"legacy-leda-lessons": "Remove retired module references", "missing-cast-reference-samples": "Add sample fixtures for cast table"}
    fields = dict(sha=SHA, task_id="lead12-cast2r", started=started, verdict="APPROVED", model="gpt-6.2-sol", family="openai",
                  reply=reply, review_profile="code", author_models=("claude-opus-5-5",), residuals=residuals, residual_titles=titles)
    new_body, old_body = recorder.build_comment(**fields), recorder.build_comment(**fields, include_open_notes=False)
    assert "Approved with 2 open notes" in new_body and "Approved with" not in old_body
    for body in (old_body, new_body):
        c = [{"id": 1, "body": body, "user": {"login": "fleet"}, "author_association": "OWNER",
              "created_at": "2026-12-30T11:01:00Z", "updated_at": "2026-12-30T11:01:00Z"}]
        assert (m := sweep.parse_marker(body)) is not None and m["verdict"] == "APPROVED"
        assert sweep.lookup_verdict(c, SHA, "fleet").state == "APPROVED"
        assert merge_queue_keeper._recorded_approval_for_head(c, SHA, "fleet") is True
        assert merge_queue_keeper._ever_approved(c, "fleet") is True
        assert recorder._published_reply(c[0]) == reply and recorder.review_round_of(c, "fleet", "f" * 40) == 2
        assert recorder.publication_of(REPOSITORY, 42, c[0])[0] is not None
        assert pr_wait._extract_trusted_verdict_comment(c, head=SHA, login="fleet", wanted_verdicts=frozenset({"APPROVED"}))[0] == "gpt-6.2-sol"
        assert sweep.parse_marker(body.replace("verdict=APPROVED", "verdict=TAMPERED")) is None
    tasks, comments, _ = _setup_p2_carry_record(monkeypatch, tmp_path, families={"anthropic"})
    write_task(tasks, task_id="lead12-cast2r", agent="codex", model="gpt-6.2-sol", reply=reply, review_profile="code", pr=42, result_sha256=hashlib.sha256(reply.encode()).hexdigest())
    comments.append({"id": 7, "body": old_body, "user": {"login": "fleet"}, "author_association": "OWNER",
                     "created_at": "2026-12-30T11:01:00Z", "updated_at": "2026-12-30T11:01:00Z"})
    assert recorder.republish_withheld("lead12-cast2r", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")["comment"] == "existing"
