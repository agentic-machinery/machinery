"""Tests for strict structured review verification (issue #5284)."""

from __future__ import annotations

import json
import subprocess
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path

import pytest

import lu_machinery.verify_review as verify_review_cli
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.orchestration import task_lifecycle
from lu_machinery.review.evidence import (
    CANONICAL_DIFF_ARGS,
    OUTCOME_LINE_MISMATCH,
    OUTCOME_OUT_OF_SCOPE,
    OUTCOME_QUOTE_MISSING,
    OUTCOME_VERIFIED,
    EvidenceError,
    changed_lines_map,
    compute_target_input_fingerprint,
    is_safe_repo_relative_path,
    match_at_line,
    path_surface_bytes,
    resolve_safe_path,
    verify_finding_evidence,
)
from lu_machinery.review.review_contract import (
    BEHAVIOR_PROOF_SCHEMA_VERSION,
    EXIT_ACTIONABLE,
    EXIT_CLEAN,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_STALE,
    EXIT_UNVERIFIABLE,
    SCHEMA_VERSION,
    AgentIdentity,
    ContractError,
    VerifyContext,
    is_packaged_review_schema,
    load_schema,
    parse_reviewer_json,
    schema_path,
    sha256_text,
    validate_reviewer_payload,
    verify_review,
)
from lu_machinery.review.target_resolution import (
    resolve_branch_target,
    resolve_commit_target,
    resolve_local_target,
    resolve_pr_target,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        env=sanitized_git_env(),
        timeout=10,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "trunk")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("print('v1')\nvalue = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _identity(**overrides: str) -> AgentIdentity:
    base = {
        "model": "test-model",
        "family": "test-family",
        "harness": "test-harness",
        "selection_reason": "fixture",
    }
    base.update(overrides)
    return AgentIdentity(**base)


def _clean_payload() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "correct",
            "explanation": "No issues on the frozen target.",
            "confidence": 0.95,
        },
        "findings": [],
    }


def _finding(
    *,
    fid: str = "F001",
    path: str = "app.py",
    start: int = 2,
    end: int | None = None,
    verbatim: str = "value = 2",
    claim_type: str = "present",
    priority: str = "P1",
    category: str = "bug",
) -> dict:
    return {
        "id": fid,
        "title": f"Title {fid}",
        "body": f"Body for {fid}",
        "priority": priority,
        "confidence": 0.8,
        "category": category,
        "location": {
            "path": path,
            "start_line": start,
            "end_line": end if end is not None else start,
            "claim_type": claim_type,
        },
        "verbatim": verbatim,
        "why_wrong": "It is wrong because the constant is incorrect.",
        "smallest_fix": "Set value = 1 instead.",
        "sources": ["none"],
    }


def _full_envelope_kwargs(repo: Path, target, **overrides):
    """Runner envelope sufficient for clean/actionable closeout."""
    fp = compute_target_input_fingerprint(repo, target)
    intended_behavior = "test intended behavior"

    def clause(surface: str) -> dict:
        return {
            "claim": intended_behavior,
            "target_input_sha256": fp,
            "command": f"prove {surface}",
            "cwd": str(repo),
            "exit_code": 0,
            "observation": f"{surface} observed",
            "evidence_ref": f"test:{surface}",
        }

    base = {
        "issue_ref": "#5284",
        "scope": {"owner_boundary": "lu_machinery/verify_review.py"},
        "author": _identity(model="author-model", family="author-family"),
        "reviewer": _identity(
            model="reviewer-model",
            family="reviewer-family",
            harness="reviewer-harness",
            selection_reason="cross-family-gate",
        ),
        "tests": {"commands": ["pytest"], "passed": True},
        "behavior_proof": {
            "schema_version": BEHAVIOR_PROOF_SCHEMA_VERSION,
            "source_aware": {"status": "pass", "clauses": [clause("source-aware")]},
            "source_blind": {
                "status": "pass",
                "clauses": [clause("source-blind")],
                "blind_enforced": False,
            },
        },
        "frozen_intended_behavior": intended_behavior,
        "routing_lineage": {
            "implementation_agent": "test-impl",
            "accountable_advisor": "test-advisor",
        },
        "expected_input_sha256": fp,
        "dispositions": {},
    }
    base.update(overrides)
    return base


def _ctx(
    repo: Path,
    target,
    raw: str,
    **kwargs,
) -> VerifyContext:
    env = _full_envelope_kwargs(repo, target, **kwargs)
    return VerifyContext(
        issue_ref=env["issue_ref"],
        scope=env["scope"],
        author=env["author"],
        reviewer=env["reviewer"],
        target=target,
        repo_root=repo,
        input_sha256=env.get("input_sha256", env["expected_input_sha256"] or ""),
        reviewer_output_sha256=sha256_text(raw),
        expected_head=env.get("expected_head"),
        expected_input_sha256=env.get("expected_input_sha256"),
        tests=env["tests"],
        behavior_proof=env["behavior_proof"],
        frozen_intended_behavior=env["frozen_intended_behavior"],
        dispositions=env["dispositions"],
        routing_lineage=env["routing_lineage"],
    )


def _cli_envelope_args(repo: Path, *, dispositions: dict | None = None) -> list[str]:
    target = resolve_local_target(repo)
    fp = compute_target_input_fingerprint(repo, target)
    intended_behavior = "test intended behavior"
    state_file = repo.parent / "behavior-proof-state.json"

    def clause(surface: str) -> dict:
        return {
            "claim": intended_behavior,
            "target_input_sha256": fp,
            "command": f"prove {surface}",
            "cwd": str(repo),
            "exit_code": 0,
            "observation": f"{surface} observed",
            "evidence_ref": f"test:{surface}",
        }

    state_file.write_text(
        json.dumps(
            {
                "baseline": {
                    "intended_behavior": intended_behavior,
                    "target": asdict(target),
                },
                "behavior_proof": {
                    "schema_version": BEHAVIOR_PROOF_SCHEMA_VERSION,
                    "source_aware": {"status": "pass", "clauses": [clause("source-aware")]},
                    "source_blind": {
                        "status": "pass",
                        "clauses": [clause("source-blind")],
                        "blind_enforced": False,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    args = [
        "--mode",
        "local",
        "--repo-root",
        str(repo),
        "--expected-input-sha256",
        fp,
        "--issue-ref",
        "#5284",
        "--scope-json",
        json.dumps({"owner_boundary": "app.py"}),
        "--author-model",
        "author-model",
        "--author-family",
        "author-family",
        "--author-harness",
        "author-harness",
        "--author-selection-reason",
        "fixture",
        "--reviewer-model",
        "reviewer-model",
        "--reviewer-family",
        "reviewer-family",
        "--reviewer-harness",
        "reviewer-harness",
        "--reviewer-selection-reason",
        "cross-family-gate",
        "--tests-json",
        json.dumps({"commands": ["pytest"], "passed": True}),
        "--behavior-proof-state-file",
        str(state_file),
        "--routing-lineage-json",
        json.dumps(
            {
                "implementation_agent": "test-impl",
                "accountable_advisor": "test-advisor",
            }
        ),
    ]
    if dispositions is not None:
        args.extend(["--dispositions-json", json.dumps(dispositions)])
    return args


# --- normalization / path safety ---------------------------------------------


def test_unsafe_paths_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    assert not is_safe_repo_relative_path("/etc/passwd")
    assert not is_safe_repo_relative_path("C:\\Windows\\System32")
    assert not is_safe_repo_relative_path("../outside")
    assert not is_safe_repo_relative_path("foo/../bar")
    assert not is_safe_repo_relative_path("")
    assert is_safe_repo_relative_path("app.py")
    with pytest.raises(EvidenceError):
        resolve_safe_path(repo, "../outside")


def test_symlink_escape_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n", encoding="utf-8")
    link = repo / "link_escape"
    link.symlink_to(outside)
    with pytest.raises(EvidenceError, match=r"symlink_escape|path_escapes"):
        # resolve_safe_path follows the symlink and must fail closed.
        resolve_safe_path(repo, "link_escape")


# --- schema / parse ----------------------------------------------------------


def test_schema_rejects_unknown_fields_and_bad_enums():
    payload = _clean_payload()
    payload["extra"] = True
    with pytest.raises(ContractError, match="schema_violation"):
        validate_reviewer_payload(payload)

    payload = _clean_payload()
    payload["findings"] = [_finding(priority="P9")]
    with pytest.raises(ContractError, match="schema_violation"):
        validate_reviewer_payload(payload)

    payload = _clean_payload()
    payload["findings"] = [_finding()]
    payload["findings"][0]["confidence"] = 1.5
    with pytest.raises(ContractError, match="schema_violation"):
        validate_reviewer_payload(payload)


def test_legacy_finding_text_fails_closed():
    legacy = "FINDING:\nFILE:LINE: app.py:1\n"
    with pytest.raises(ContractError, match="legacy_FINDING"):
        parse_reviewer_json(legacy)


def test_non_json_chatter_fails_closed():
    with pytest.raises(ContractError, match="non_json"):
        parse_reviewer_json('Here is my review:\n{"schema_version": "x"}\nThanks!')


@pytest.mark.parametrize("info", ["json", ""])
def test_reply_that_is_one_json_fence_parses_as_bare_json(info):
    """#12390: a Cursor Grok reply that is only a fenced findings object is a receipt."""
    payload = {"schema_version": "code-review-findings.v1", "findings": []}
    bare = json.dumps(payload, indent=2)
    assert parse_reviewer_json(f"```{info}\n{bare}\n```\n") == parse_reviewer_json(bare) == payload


@pytest.mark.parametrize(
    "raw",
    [
        'Here is the review:\n```json\n{"findings": []}\n```',
        '```json\n{"findings": []}\n```\n```json\n{"findings": []}\n```',
        '```json\n{"findings": []}',
        '> ```json\n> {"findings": []}\n> ```',
        '```python\n{"findings": []}\n```',
        '```json\n{"findings": []}\n```\nThanks.',
        '~~~\nVERDICT: APPROVE\nSCORE: 9/10\n```json\n{"findings": []}\n```\n~~~',
        '```json\n{"findings": [], "overall": {"explanation": "a\x00b"}}\n```',
    ],
    ids=["prose", "two-fences", "unclosed", "blockquote", "python", "trailing-text", "fenced-envelope", "nul"],
)
def test_fence_with_prose_or_extra_blocks_still_fails_closed(raw):
    with pytest.raises(ContractError):
        parse_reviewer_json(raw)


def test_empty_input_is_incomplete():
    with pytest.raises(ContractError) as exc:
        parse_reviewer_json("   ")
    assert exc.value.exit_code == EXIT_INCOMPLETE


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "bare",
        "trailing-prose",
        "crlf",
        "empty-info",
        "request-changes",
        "blocked",
        "mismatch",
        "missing-json",
        "duplicate-verdict",
        "duplicate-score",
        "multiple-blocks",
        "bad-score",
        "leading-chatter",
        "schema",
        "non-object",
        "unclosed",
        "nested-block",
        "cr-duplicate-verdict",
        "cr-duplicate-score",
        "decorated-verdict",
        "lowercase-score",
        "deep-markdown",
        "deep-json",
        "invalid-duplicate-verdict",
    ],
)
def test_review_loop_envelope_contract(tmp_path, case):
    """The recorder's reply must yield a receipt without rewriting its bytes."""
    repo = _init_repo(tmp_path)
    target = resolve_local_target(repo)
    payload = _clean_payload()
    verdict = "APPROVE"
    if case == "request-changes":
        verdict = "REQUEST_CHANGES"
        payload["overall"]["correctness"] = "incorrect"
    if case == "blocked":
        verdict = "BLOCKED"
        payload["overall"]["correctness"] = "uncertain"
        payload["missing_capabilities"] = ["shell"]
    if case == "mismatch":
        payload["overall"]["correctness"] = "incorrect"
    if case == "schema":
        payload["unexpected"] = True
    block = json.dumps([] if case == "non-object" else payload)
    raw = f"VERDICT: {verdict}\nSCORE: 9/10 Checked.\n\n```json\n{block}\n```\n"
    if case == "bare":
        raw = json.dumps(payload)
    elif case == "trailing-prose":
        raw += "Follow-up discussion is not review evidence.\n"
    elif case == "crlf":
        raw = raw.replace("\n", "\r\n")
    elif case == "empty-info":
        raw = raw.replace("```json", "```")
    elif case == "missing-json":
        raw = "VERDICT: APPROVE\nSCORE: 9/10 Checked.\n"
    elif case == "duplicate-verdict":
        raw += "VERDICT: APPROVE\n"
    elif case == "duplicate-score":
        raw += "SCORE: 9/10\n"
    elif case == "multiple-blocks":
        raw += f"\n```json\n{block}\n```\n"
    elif case == "bad-score":
        raw = raw.replace("9/10", "90/10")
    elif case == "leading-chatter":
        raw = "Here is the review.\n" + raw
    elif case == "unclosed":
        raw = raw.removesuffix("```\n")
    elif case == "nested-block":
        raw = raw.replace("```json\n", "> ```json\n> ").replace("\n```\n", "\n> ```\n")
    elif case == "cr-duplicate-verdict":
        raw = (raw + "VERDICT: REQUEST_CHANGES\n").replace("\n", "\r")
    elif case == "cr-duplicate-score":
        raw = (raw + "SCORE: 8/10\n").replace("\n", "\r")
    elif case == "decorated-verdict":
        raw += "**verdict:** REQUEST_CHANGES\n"
    elif case == "lowercase-score":
        raw += "score: 8/10\n"
    elif case == "deep-markdown":
        raw += "- " * 10 + "x\n\n"
    elif case == "deep-json":
        raw = raw.replace(block, "[" * 10000 + "0" + "]" * 10000)
    elif case == "invalid-duplicate-verdict":
        raw += "VERDICT: INVALID\n"
    review_file = tmp_path / "review.txt"
    review_file.write_bytes(raw.encode())
    assert verify_review_cli._read_review(None, False, review_file) == raw
    result = verify_review(raw, _ctx(repo, target, raw))
    expected = {
        "valid": EXIT_CLEAN,
        "bare": EXIT_CLEAN,
        "trailing-prose": EXIT_CLEAN,
        "crlf": EXIT_CLEAN,
        "empty-info": EXIT_CLEAN,
        "request-changes": EXIT_ACTIONABLE,
        "blocked": EXIT_INCOMPLETE,
    }.get(case, EXIT_INVALID)
    assert result.exit_code == expected
    assert result.receipt["reviewer_output_sha256"] == sha256_text(raw)
    if expected == EXIT_INVALID:
        assert result.error
    else:
        assert result.payload == payload


@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "dirty-copy",
        "forged-quote",
        "wrong-line",
        "inflated-range",
        "absent",
        "symlink",
        "blocking",
        "escalate",
        "invalid-disposition",
        "missing-disposition",
        "missing-rationale",
        "no-head",
    ],
)
def test_unchanged_follow_up_evidence_uses_exact_head(tmp_path, case):
    """Only a justified follow-up may cite a regular unchanged file at the head."""
    repo = _init_repo(tmp_path)
    (repo / "context.py").write_text("context = 1\n", encoding="utf-8")
    (repo / "link.py").symlink_to("context.py")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "context")
    (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "change")
    target = resolve_commit_target(repo, _git(repo, "rev-parse", "HEAD").stdout.strip())
    finding = _finding(path="context.py", start=1, verbatim="context = 1", priority="P3")
    disposition = {"disposition": "follow_up", "rationale": "Nonblocking existing context."}
    dispositions = {"F001": disposition}
    if case == "dirty-copy":
        (repo / "context.py").write_text("context = 99\n", encoding="utf-8")
    elif case == "forged-quote":
        finding["verbatim"] = "context = 99"
    elif case == "wrong-line":
        finding["location"].update(start_line=2, end_line=2)
    elif case == "inflated-range":
        finding["location"]["end_line"] = 2
    elif case == "absent":
        finding["location"]["path"] = "untracked.py"
        (repo / "untracked.py").write_text("context = 1\n", encoding="utf-8")
    elif case == "symlink":
        finding["location"]["path"] = "link.py"
    elif case in {"blocking", "escalate", "invalid-disposition"}:
        disposition["disposition"] = {
            "blocking": "in_scope_blocker",
            "escalate": "stop_and_escalate",
            "invalid-disposition": "invalid",
        }[case]
    elif case == "missing-disposition":
        dispositions = {}
    elif case == "missing-rationale":
        disposition["rationale"] = " "
    elif case == "no-head":
        target = replace(target, head_sha=None)
        check = verify_finding_evidence(
            finding, repo_root=repo, target=target, changed_lines={}, allow_unchanged_follow_up=True
        )
        assert check.outcome == OUTCOME_OUT_OF_SCOPE
        return
    payload = _clean_payload()
    payload["findings"] = [finding]
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw, dispositions=dispositions))
    if case in {"matching", "dirty-copy", "forged-quote", "wrong-line", "inflated-range", "absent", "symlink"}:
        assert result.exit_code == EXIT_ACTIONABLE
        if case in {"matching", "dirty-copy"}:
            assert result.receipt["findings"][0]["outcome"] == OUTCOME_VERIFIED
            assert result.receipt["unverified_follow_up_notes"] == []
        else:
            assert result.receipt["findings"][0]["outcome"] != OUTCOME_VERIFIED
            assert result.receipt["unverified_follow_up_notes"] == result.receipt["findings"]
        receipt_path = tmp_path / "receipt.json"
        receipt_path.write_text(json.dumps(result.receipt))
        record = {
            "details": {
                "behavior_proof_receipt": {
                    "receipt_path": str(receipt_path),
                    "receipt_sha256": "sha256:" + sha256_text(receipt_path.read_text()),
                    "input_sha256": result.receipt["target"]["input_sha256"],
                    "target_sha": target.head_sha,
                }
            }
        }
        assert task_lifecycle._behavior_proof_reference_error(record, head_sha=target.head_sha) is None
    else:
        assert result.exit_code == EXIT_UNVERIFIABLE
        assert result.receipt["findings"][0]["outcome"] != OUTCOME_VERIFIED


# --- target modes ------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["quote_missing", "line_mismatch", "out_of_scope"])
def test_approved_unverified_follow_up_retains_evidence_failure(tmp_path, outcome):
    """APPROVE retains exact evidence failures rather than refusing or verifying notes."""
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\n    value = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    finding = _finding(verbatim="    value = 2", priority="P3")
    if outcome == "quote_missing":
        finding["verbatim"] = "value = 2"
    elif outcome == "line_mismatch":
        finding["location"]["end_line"] = 3
    else:
        finding.update(verbatim="print('v1')")
        finding["location"].update(start_line=1, end_line=1)
    payload = _clean_payload()
    payload["findings"] = [finding]
    raw = "VERDICT: APPROVE\nSCORE: 9/10\n```json\n" + json.dumps(payload) + "\n```\n"
    result = verify_review(raw, _ctx(repo, target, raw, dispositions={
        "F001": {"disposition": "follow_up", "rationale": "CTO owns this nonblocking note."},
    }))
    assert result.exit_code == EXIT_ACTIONABLE
    assert result.error is None
    assert result.final_disposition == "actionable"
    assert result.payload == payload
    check = verify_finding_evidence(finding, repo_root=repo, target=target,
                                    changed_lines=changed_lines_map(repo, target))
    note = result.receipt["unverified_follow_up_notes"][0]
    assert note == result.receipt["findings"][0]
    assert note["outcome"] == check.outcome == outcome
    assert note["detail"] == check.detail
    assert result.receipt["reviewer_output_sha256"] == sha256_text(raw)


@pytest.mark.parametrize("case", [
    "blocking", "escalate", "incorrect", "uncertain", "unsafe-path", "schema",
    "header-disagreement", "missing-disposition", "invalid-disposition", "blank-rationale",
    "stale-head", "stale-input", "same-family", "missing-lineage", "failed-proof", "failed-tests",
])
def test_unverified_follow_up_never_bypasses_refusals(tmp_path, case):
    """Unverified notes cannot turn failed approval, provenance or proof gates into approval."""
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "change")
    target = resolve_commit_target(repo, _git(repo, "rev-parse", "HEAD").stdout.strip())
    payload = _clean_payload()
    payload["findings"] = [_finding(verbatim="not in the target", priority="P3")]
    dispositions = {"F001": {"disposition": "follow_up", "rationale": "CTO owns this note."}}
    env = _full_envelope_kwargs(repo, target, dispositions=dispositions)
    if case in {"blocking", "escalate", "invalid-disposition"}:
        dispositions["F001"]["disposition"] = {
            "blocking": "in_scope_blocker", "escalate": "stop_and_escalate",
            "invalid-disposition": "invalid",
        }[case]
    elif case in {"incorrect", "uncertain"}:
        payload["overall"]["correctness"] = case
    elif case == "unsafe-path":
        payload["findings"][0]["location"]["path"] = "../app.py"
    elif case == "schema":
        payload["findings"][0]["priority"] = "P9"
    elif case == "missing-disposition":
        dispositions.clear()
    elif case == "blank-rationale":
        dispositions["F001"]["rationale"] = " "
    elif case == "stale-head":
        env["expected_head"] = "a" * 40
    elif case == "stale-input":
        env["expected_input_sha256"] = "a" * 64
    elif case == "same-family":
        env["reviewer"].family = env["author"].family
    elif case == "missing-lineage":
        env["routing_lineage"] = {}
    elif case == "failed-proof":
        env["behavior_proof"]["source_blind"]["status"] = "fail"
    elif case == "failed-tests":
        env["tests"]["passed"] = False
    raw = json.dumps(payload)
    if case == "header-disagreement":
        raw = "VERDICT: REQUEST_CHANGES\nSCORE: 5/10\n```json\n" + raw + "\n```"
    result = verify_review(raw, _ctx(repo, target, raw, **env))
    assert result.exit_code != EXIT_CLEAN
    assert result.exit_code != EXIT_ACTIONABLE or result.error is not None
    if result.payload:
        assert result.payload["findings"] == payload["findings"]


def test_local_target_verified_and_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    assert "app.py" in target.changed_paths

    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "value should remain 1.",
            "confidence": 0.9,
        },
        "findings": [_finding(start=2, verbatim="value = 2")],
    }
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {
                    "disposition": "in_scope_blocker",
                    "rationale": "bad constant",
                }
            },
        ),
    )
    assert result.exit_code == EXIT_ACTIONABLE
    assert result.validations[0].outcome == OUTCOME_VERIFIED
    assert result.validations[0].matched_line == 2
    assert result.receipt["target"]["mode"] == "local"
    # input_sha256 is target fingerprint, not reviewer JSON hash
    assert result.receipt["target"]["input_sha256"] == compute_target_input_fingerprint(repo, target)
    assert result.receipt["reviewer_output_sha256"] == sha256_text(raw)
    assert result.receipt["author"]["family"] == "author-family"
    assert result.receipt["reviewer"]["model"] == "reviewer-model"


def test_local_clean_review_exit_zero(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.exit_code == EXIT_CLEAN
    assert result.final_disposition == "clean"


def test_commit_target_quote_and_line_checks(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    _git(repo, "commit", "-aq", "-m", "bad value")
    target = resolve_commit_target(repo, "HEAD")

    # verified
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "bad constant",
            "confidence": 0.9,
        },
        "findings": [_finding(start=2, verbatim="value = 2")],
    }
    raw = json.dumps(payload)
    ok = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {"disposition": "in_scope_blocker", "rationale": "x"},
            },
        ),
    )
    assert ok.validations[0].outcome == OUTCOME_VERIFIED

    # line_mismatch: quote exists at 2 but claimed 1
    payload["findings"] = [_finding(start=1, verbatim="value = 2")]
    raw = json.dumps(payload)
    mm = verify_review(raw, _ctx(repo, target, raw))
    assert mm.validations[0].outcome == OUTCOME_LINE_MISMATCH
    assert mm.validations[0].matched_line == 2
    assert mm.exit_code == EXIT_UNVERIFIABLE

    # quote_missing
    payload["findings"] = [_finding(start=2, verbatim="value = 999")]
    raw = json.dumps(payload)
    qm = verify_review(raw, _ctx(repo, target, raw))
    assert qm.validations[0].outcome == OUTCOME_QUOTE_MISSING
    assert qm.exit_code == EXIT_UNVERIFIABLE


def test_branch_target(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "branch", "feature")
    _git(repo, "checkout", "-q", "feature")
    (repo / "app.py").write_text("print('v1')\nvalue = 3\n", encoding="utf-8")
    _git(repo, "commit", "-aq", "-m", "feature change")
    target = resolve_branch_target(repo, "feature", "trunk")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "value wrong",
            "confidence": 0.7,
        },
        "findings": [_finding(start=2, verbatim="value = 3")],
    }
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {"disposition": "follow_up", "rationale": "scope note"},
            },
        ),
    )
    assert result.validations[0].outcome == OUTCOME_VERIFIED
    assert result.receipt["target"]["mode"] == "branch"
    assert result.receipt["target"]["base_sha"]
    assert result.receipt["target"]["head_sha"]


def test_pr_target(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", "https://github.com/example/catalog.git")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    # Simulate a second commit as PR head.
    (repo / "app.py").write_text("print('v1')\nvalue = 4\n", encoding="utf-8")
    _git(repo, "commit", "-aq", "-m", "pr head")
    head2 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    base = _git(repo, "rev-parse", "HEAD^").stdout.strip()
    from tests.review.test_review_target_resolution import _publish_pr_branch

    _publish_pr_branch(repo, "feature", head2)

    def fake_gh(args, cwd, timeout=30.0):
        class R:
            returncode = 0
            stdout = json.dumps(
                {
                    "number": 99,
                    "state": "OPEN",
                    "baseRefName": "trunk",
                    "baseRefOid": base,
                    "headRefName": "feature",
                    "headRefOid": head2,
                    "isCrossRepository": False,
                }
            )
            stderr = ""

        return R()

    monkeypatch.setattr(
        "lu_machinery.review.target_resolution._run_gh",
        fake_gh,
    )
    target = resolve_pr_target(repo, 99)
    assert target.mode == "pr"
    assert target.head_sha == head2
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "pr defect",
            "confidence": 0.8,
        },
        "findings": [_finding(start=2, verbatim="value = 4")],
    }
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {"disposition": "in_scope_blocker", "rationale": "pr"},
            },
        ),
    )
    assert result.validations[0].outcome == OUTCOME_VERIFIED
    assert result.receipt["target"]["mode"] == "pr"
    # unused var guard
    assert head


# --- scope / stale / adversarial ---------------------------------------------


def test_unknown_changed_path_is_out_of_scope(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "x",
            "confidence": 0.5,
        },
        "findings": [
            _finding(path="other.py", start=1, verbatim="nope"),
        ],
    }
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.validations[0].outcome == OUTCOME_OUT_OF_SCOPE
    assert result.exit_code == EXIT_UNVERIFIABLE


def test_unchanged_line_out_of_scope_for_present_claim(tmp_path):
    repo = _init_repo(tmp_path)
    # Change only line 2; claim present defect on line 1 (unchanged content).
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "x",
            "confidence": 0.5,
        },
        "findings": [
            _finding(start=1, verbatim="print('v1')"),
        ],
    }
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.validations[0].outcome == OUTCOME_OUT_OF_SCOPE


def test_missing_claim_allows_contextual_evidence_without_changed_line(tmp_path):
    """Missing-code claims need path-in-scope + verbatim context, not a fake diff line."""
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    # Contextual evidence on an unchanged line is OK for claim_type=missing.
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "guard missing after print",
            "confidence": 0.6,
        },
        "findings": [
            _finding(
                start=1,
                verbatim="print('v1')",
                claim_type="missing",
            )
        ],
    }
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {"disposition": "follow_up", "rationale": "context ok"},
            },
        ),
    )
    assert result.validations[0].outcome == OUTCOME_VERIFIED


def test_stale_head_fails_closed(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "commit", "-aq", "-m", "v2")
    target = resolve_commit_target(repo, "HEAD")
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(repo, target, raw, expected_head="0" * 40),
    )
    assert result.exit_code == EXIT_STALE
    assert "stale_head" in (result.error or "")


def test_stale_input_hash_fails_closed(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(repo, target, raw, expected_input_sha256="deadbeef" * 8),
    )
    assert result.exit_code == EXIT_STALE
    assert "stale_input_hash" in (result.error or "")


def test_multi_finding_all_preserved_and_ordered(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\nextra = 3\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "two issues",
            "confidence": 0.8,
        },
        "findings": [
            _finding(fid="F2", start=3, verbatim="extra = 3"),
            _finding(fid="F1", start=2, verbatim="value = 2"),
        ],
    }
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F1": {"disposition": "in_scope_blocker", "rationale": "a"},
                "F2": {"disposition": "follow_up", "rationale": "b"},
            },
        ),
    )
    assert [v.id for v in result.validations] == ["F1", "F2"]
    assert all(v.outcome == OUTCOME_VERIFIED for v in result.validations)
    assert result.exit_code == EXIT_ACTIONABLE


def test_uncertain_without_findings_is_incomplete(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('x')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "uncertain",
            "explanation": "Could not finish review.",
            "confidence": 0.2,
        },
        "findings": [],
    }
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.exit_code == EXIT_INCOMPLETE


def test_receipt_includes_required_envelope_fields(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(raw, _ctx(repo, target, raw))
    r = result.receipt
    assert r["schema_version"] == "code-review-receipt.v1"
    assert r["issue_ref"] == "#5284"
    assert "scope" in r
    assert r["author"]["model"]
    assert r["reviewer"]["selection_reason"]
    assert r["target"]["changed_paths"]
    assert r["target"]["input_sha256"] == compute_target_input_fingerprint(repo, target)
    assert r["reviewer_output_sha256"] == sha256_text(raw)
    assert r["tests"]["passed"] is True
    assert "source_aware" in r["behavior_proof"]
    assert "source_blind" in r["behavior_proof"]
    assert r["routing_lineage"]["accountable_advisor"] == "test-advisor"
    assert r["final_disposition"] == "clean"


# --- fingerprint / location / envelope (review cycle 1) ----------------------


def test_target_fingerprint_changes_after_local_mutation(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target1 = resolve_local_target(repo)
    fp1 = compute_target_input_fingerprint(repo, target1)
    (repo / "app.py").write_text("print('v1')\nvalue = 3\n", encoding="utf-8")
    target2 = resolve_local_target(repo)
    fp2 = compute_target_input_fingerprint(repo, target2)
    assert fp1 != fp2
    assert len(fp1) == 64


def test_target_fingerprint_ignores_equivalent_ref_description(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "feature")
    target = resolve_commit_target(repo, "HEAD")
    equivalent_ref = replace(target, description="same commit via branch name")

    assert compute_target_input_fingerprint(repo, target) == compute_target_input_fingerprint(repo, equivalent_ref)


def test_missing_expected_fingerprint_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(repo, target, raw, expected_input_sha256=None),
    )
    assert result.exit_code == EXIT_INCOMPLETE
    assert "expected_input_sha256" in (result.error or "")


def test_missing_lineage_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(repo, target, raw, routing_lineage={}),
    )
    assert result.exit_code == EXIT_INCOMPLETE
    assert "routing_lineage" in (result.error or "")
    assert result.receipt["routing_lineage"] == {}


def test_placeholder_identity_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            author=_identity(model="unknown", family="unspecified"),
            reviewer=_identity(selection_reason="not_provided"),
        ),
    )
    assert result.exit_code == EXIT_INCOMPLETE
    assert "placeholder" in (result.error or "")


def test_duplicate_quote_later_occurrence_verifies(tmp_path):
    repo = _init_repo(tmp_path)
    # Same line text appears twice; claim the later occurrence.
    (repo / "app.py").write_text(
        "flag = True\nshared = 1\nmiddle = 0\nshared = 1\n",
        encoding="utf-8",
    )
    target = resolve_local_target(repo)
    assert match_at_line((repo / "app.py").read_text(encoding="utf-8"), "shared = 1", 4)[0]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "later dup",
            "confidence": 0.8,
        },
        "findings": [_finding(start=4, end=4, verbatim="shared = 1")],
    }
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {"disposition": "in_scope_blocker", "rationale": "dup"},
            },
        ),
    )
    assert result.validations[0].outcome == OUTCOME_VERIFIED
    assert result.validations[0].matched_line == 4
    assert result.exit_code == EXIT_ACTIONABLE


def test_inflated_range_fails_line_mismatch(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\nextra = 9\n", encoding="utf-8")
    target = resolve_local_target(repo)
    # One-line quote claiming a multi-line inflated range.
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "inflated",
            "confidence": 0.8,
        },
        "findings": [_finding(start=2, end=3, verbatim="value = 2")],
    }
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.validations[0].outcome == OUTCOME_LINE_MISMATCH
    assert "range_span_mismatch" in result.validations[0].detail
    assert result.exit_code == EXIT_UNVERIFIABLE


def test_short_range_normalizes_to_canonical_end(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "short range",
            "confidence": 0.8,
        },
        "findings": [
            _finding(start=1, end=1, verbatim="a = 1\nb = 2"),
        ],
    }
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.validations[0].outcome == OUTCOME_VERIFIED
    assert result.validations[0].matched_line == 1
    assert result.validations[0].detail == "matched_at_line:1"


def test_normalize_endpoint_underclaim_only_rejects_inflated(tmp_path):
    """Verbatim match at start normalizes short claims but rejects inflated endpoints."""
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    target = resolve_local_target(repo)
    changed_lines = changed_lines_map(repo, target)

    # Under-claim: one-line end for a two-line quote normalizes to verified.
    under = verify_finding_evidence(
        _finding(start=1, end=1, verbatim="a = 1\nb = 2"),
        repo_root=repo,
        target=target,
        changed_lines=changed_lines,
    )
    assert under.outcome == OUTCOME_VERIFIED
    assert under.detail == "matched_at_line:1"

    # Inflated claim: verbatim matches at start but end_line covers unquoted lines.
    inflated = verify_finding_evidence(
        _finding(start=1, end=3, verbatim="a = 1\nb = 2"),
        repo_root=repo,
        target=target,
        changed_lines=changed_lines,
    )
    assert inflated.outcome == OUTCOME_LINE_MISMATCH
    assert "range_span_mismatch" in inflated.detail
    assert "expected_end=2" in inflated.detail


def test_decode_failure_is_fail_closed_evidence(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)

    def boom(*_a, **_k):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

    monkeypatch.setattr("lu_machinery.review.evidence.load_file_text", boom)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "x",
            "confidence": 0.5,
        },
        "findings": [_finding(start=2, verbatim="value = 2")],
    }
    raw = json.dumps(payload)
    result = verify_review(raw, _ctx(repo, target, raw))
    assert result.validations[0].outcome == OUTCOME_QUOTE_MISSING
    assert "decode" in result.validations[0].detail or "read_or_decode" in result.validations[0].detail
    assert result.exit_code == EXIT_UNVERIFIABLE


def test_disposition_unknown_id_and_missing_rationale(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "x",
            "confidence": 0.9,
        },
        "findings": [_finding(start=2, verbatim="value = 2")],
    }
    raw = json.dumps(payload)
    # Unknown disposition key
    r1 = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "OTHER": {"disposition": "in_scope_blocker", "rationale": "x"},
            },
        ),
    )
    assert r1.exit_code not in (EXIT_CLEAN, EXIT_ACTIONABLE)
    assert "disposition" in (r1.error or "")

    # Missing rationale
    r2 = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={"F001": {"disposition": "in_scope_blocker", "rationale": ""}},
        ),
    )
    assert r2.exit_code == EXIT_INCOMPLETE
    assert "rationale" in (r2.error or "")


# --- CLI ---------------------------------------------------------------------


def test_cli_receipt_path_and_forbidden_paths(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    review = tmp_path / "review.json"
    review.write_text(json.dumps(_clean_payload()), encoding="utf-8")
    receipt = tmp_path / "out" / "receipt.json"

    code = verify_review_cli.main(
        [
            "--review-file",
            str(review),
            *_cli_envelope_args(repo),
            "--receipt-path",
            str(receipt),
        ]
    )
    assert code == EXIT_CLEAN
    assert receipt.is_file()
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["final_disposition"] == "clean"
    assert data["reviewer_output_sha256"]
    assert data["target"]["input_sha256"] != data["reviewer_output_sha256"]

    forbidden = tmp_path / "data" / "telemetry" / "receipt.json"
    code2 = verify_review_cli.main(
        [
            "--review-file",
            str(review),
            *_cli_envelope_args(repo),
            "--receipt-path",
            str(forbidden),
        ]
    )
    assert code2 == EXIT_INVALID


def test_cli_receipt_path_refuses_direct_task_store_and_allows_task_artifacts(tmp_path, monkeypatch, capsys):
    """Defect class: verify_review writes a receipt JSON directly into the flat task store."""
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    review = tmp_path / "review.json"
    review.write_text(json.dumps(_clean_payload()), encoding="utf-8")

    store = tmp_path / "task-store"
    (store / "archive").mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(store))

    link_dir = tmp_path / "tasks-link"
    link_dir.symlink_to(store)
    outside_link = tmp_path / "alias.behavior-receipt.json"
    outside_link.symlink_to(store / "via-symlink.behavior-receipt.json")

    for blocked in (
        store / "t1.behavior-receipt.json",
        store / "archive" / "t1.behavior-receipt.json",
        link_dir / "t1.behavior-receipt.json",
        outside_link,
        tmp_path / "other" / "batch_state" / "tasks" / "t1.behavior-receipt.json",
    ):
        capsys.readouterr()
        code = verify_review_cli.main(
            [
                "--review-file",
                str(review),
                *_cli_envelope_args(repo),
                "--receipt-path",
                str(blocked),
            ]
        )
        assert code == EXIT_INVALID, f"expected EXIT_INVALID for {blocked}"
        assert "receipt_path_forbidden" in capsys.readouterr().err
        assert not (store / "t1.behavior-receipt.json").exists()
        assert not (store / "archive" / "t1.behavior-receipt.json").exists()
        assert not (store / "via-symlink.behavior-receipt.json").exists()

    allowed = store / "t1.artifacts" / "behavior-receipt.json"
    code_ok = verify_review_cli.main(
        [
            "--review-file",
            str(review),
            *_cli_envelope_args(repo),
            "--receipt-path",
            str(allowed),
        ]
    )
    assert code_ok == EXIT_CLEAN
    assert allowed.is_file()

    # F2 regression: without a configured state root, a symlinked conventional batch_state/tasks
    # (or archive), including when reached through parent-directory aliases, still refuses direct
    # writes while allowing writes under <task>.artifacts/. Symlink loops also fail closed cleanly.
    from lu_machinery.common import repo_root as repo_root_mod

    monkeypatch.delenv("LU_TASKS_DIR", raising=False)
    monkeypatch.setattr(
        "lu_machinery.common.task_store_paths.state_root",
        lambda: (_ for _ in ()).throw(repo_root_mod.MachineryConfigError("no state root")),
    )
    backing = tmp_path / "external-backing"
    backing_archive = tmp_path / "external-archive-backing"
    backing_deep = backing / "deep" / "dir"
    backing_deep.mkdir(parents=True)
    backing_archive.mkdir()
    (backing / "nested").symlink_to(backing_deep)
    conv_parent = tmp_path / "conv" / "batch_state"
    conv_parent.mkdir(parents=True)
    conv_tasks = conv_parent / "tasks"
    conv_tasks.symlink_to(backing)
    (backing / "archive").symlink_to(backing_archive)
    alias_tasks = tmp_path / "alias-tasks"
    alias_tasks.symlink_to(conv_tasks)
    alias_parent = tmp_path / "alias-parent"
    alias_parent.symlink_to(conv_parent)
    loop_a = tmp_path / "loop-a"
    loop_b = tmp_path / "loop-b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    existing_file = tmp_path / "existing-file"
    existing_file.write_text("not a dir\n", encoding="utf-8")

    for conv_blocked in (
        conv_tasks / "t2.behavior-receipt.json",
        conv_tasks / "archive" / "t2.behavior-receipt.json",
        conv_tasks / "t2.artifacts" / ".." / "t2.behavior-receipt.json",
        alias_tasks / "t2.behavior-receipt.json",
        alias_tasks / "archive" / "t2.behavior-receipt.json",
        alias_tasks / "t2.artifacts" / ".." / "t2.behavior-receipt.json",
        alias_tasks / "nested" / ".." / ".." / "t2.behavior-receipt.json",
        alias_parent / "tasks" / "t2.behavior-receipt.json",
        loop_a / "t2.behavior-receipt.json",
        existing_file / "t2.behavior-receipt.json",
    ):
        capsys.readouterr()
        code_conv = verify_review_cli.main(
            [
                "--review-file",
                str(review),
                *_cli_envelope_args(repo),
                "--receipt-path",
                str(conv_blocked),
            ]
        )
        assert code_conv == EXIT_INVALID, f"expected EXIT_INVALID for {conv_blocked}"
        assert "receipt_path_forbidden" in capsys.readouterr().err
    assert not (backing / "t2.behavior-receipt.json").exists()
    assert not (backing_archive / "t2.behavior-receipt.json").exists()

    for conv_allowed in (
        conv_tasks / "t2.artifacts" / "behavior-receipt.json",
        alias_tasks / "t3.artifacts" / "behavior-receipt.json",
    ):
        code_conv_ok = verify_review_cli.main(
            [
                "--review-file",
                str(review),
                *_cli_envelope_args(repo),
                "--receipt-path",
                str(conv_allowed),
            ]
        )
        assert code_conv_ok == EXIT_CLEAN
        assert conv_allowed.is_file()

    # Closed-list rows outside the task store: a dangling symlink, a directory at the target and a
    # `missing/..` spelling are refused before anything is created; a spelling over the kernel's path
    # limit is refused as given; an OSError while writing is a typed refusal, not a traceback.
    outside = tmp_path / "outside"
    outside.mkdir()
    dangling = outside / "dangling.json"
    dangling.symlink_to(outside / "dangling-target.json")
    dir_target = outside / "dir-target.json"
    dir_target.mkdir()
    for refused in (dangling, dir_target, outside / "missing" / ".." / "receipt.json"):
        capsys.readouterr()
        code_refused = verify_review_cli.main(
            ["--review-file", str(review), *_cli_envelope_args(repo), "--receipt-path", str(refused)]
        )
        assert code_refused == EXIT_INVALID, f"expected EXIT_INVALID for {refused}"
        assert "receipt_path_unwritable" in capsys.readouterr().err
    capsys.readouterr()
    with pytest.raises(SystemExit) as too_long:
        verify_review_cli.main(
            ["--review-file", str(review), *_cli_envelope_args(repo), "--receipt-path", f"{outside}{'/' * 5000}r.json"]
        )
    assert too_long.value.code == 2
    assert "path limit" in capsys.readouterr().err

    disk_full = outside / "disk-full.json"
    original_write_text = Path.write_text

    def _write_text(self, *args, **kwargs):
        if self == disk_full:
            raise OSError(28, "No space left on device")
        return original_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _write_text)
    code_full = verify_review_cli.main(
        ["--review-file", str(review), *_cli_envelope_args(repo), "--receipt-path", str(disk_full)]
    )
    assert code_full == EXIT_INVALID
    assert "receipt_path_unwritable" in capsys.readouterr().err
    assert sorted(path.name for path in outside.iterdir()) == ["dangling.json", "dir-target.json"]
    assert list(dir_target.iterdir()) == []


def test_cli_issue_mode_posts_opt_in_comment(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "overall": {
            "correctness": "incorrect",
            "explanation": "bad",
            "confidence": 0.9,
        },
        "findings": [_finding(start=2, verbatim="value = 2")],
    }
    calls: list[list[str]] = []

    def fake_run(cmd, input_text=None):
        calls.append(cmd)
        if isinstance(cmd, verify_review_cli.Request):
            assert cmd.verb == "issue-comment"
            return ""
        if cmd[:3] == ["gh", "issue", "view"]:
            return json.dumps({"comments": [{"body": json.dumps(payload), "authorAssociation": "MEMBER"}]})
        if cmd[:3] == ["gh", "issue", "comment"]:
            return ""
        raise AssertionError(cmd)

    monkeypatch.setattr(verify_review_cli, "_run", fake_run)
    code = verify_review_cli.main(
        [
            "--issue",
            "5284",
            *_cli_envelope_args(
                repo,
                dispositions={
                    "F001": {
                        "disposition": "in_scope_blocker",
                        "rationale": "introduced here",
                    }
                },
            ),
            "--post-comment",
            "--print-findings",
        ]
    )
    assert code == EXIT_ACTIONABLE
    out = capsys.readouterr().out
    assert "verified" in out
    assert calls[-1].verb == "issue-comment"
    assert calls[-1].fields["number"] == 5284


def test_cli_emit_target_manifest_source_blind(tmp_path, capsys):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    code = verify_review_cli.main(["--emit-target-manifest", "--mode", "local", "--repo-root", str(repo)])
    assert code == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["schema_version"] == "code-review-target-manifest.v1"
    assert data["mode"] == "local"
    assert "app.py" in data["changed_paths"]
    assert len(data["input_sha256"]) == 64
    # Mutate and re-emit — fingerprint must change.
    (repo / "app.py").write_text("print('v1')\nvalue = 9\n", encoding="utf-8")
    code2 = verify_review_cli.main(["--emit-target-manifest", "--mode", "local", "--repo-root", str(repo)])
    assert code2 == 0
    data2 = json.loads(capsys.readouterr().out)
    assert data2["input_sha256"] != data["input_sha256"]


@pytest.mark.parametrize("disposition", ["follow_up", "in_scope_blocker"])
def test_correct_with_nonblocking_findings_stays_actionable_and_passes_lifecycle(
    tmp_path,
    disposition,
):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "change")
    target = resolve_commit_target(repo, _git(repo, "rev-parse", "HEAD").stdout.strip())
    payload = _clean_payload()
    payload["overall"]["explanation"] = "No blocking finding under section 8.4."
    payload["findings"] = [_finding(start=2, priority="P3", category="style")]
    raw = json.dumps(payload)
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            dispositions={
                "F001": {"disposition": disposition, "rationale": "Non-blocking at this head."},
            },
        ),
    )

    assert result.exit_code == EXIT_ACTIONABLE
    assert result.final_disposition == "actionable"
    assert result.error is None
    assert result.receipt["error"] is None
    assert result.receipt["reviewer_payload"]["overall"]["correctness"] == "correct"
    assert result.receipt["reviewer_payload"]["finding_ids"] == ["F001"]
    assert result.receipt["findings"][0]["outcome"] == OUTCOME_VERIFIED
    assert result.receipt["findings"][0]["disposition"] == disposition
    receipt_bytes = (json.dumps(result.receipt) + "\n").encode()
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_bytes(receipt_bytes)
    reference = {
        "details": {
            "behavior_proof_receipt": {
                "receipt_path": str(receipt_path.resolve()),
                "receipt_sha256": "sha256:" + sha256_text(receipt_bytes.decode()),
                "input_sha256": result.receipt["target"]["input_sha256"],
                "target_sha": target.head_sha,
            }
        }
    }

    assert task_lifecycle._behavior_proof_reference_error(reference, head_sha=target.head_sha) is None
    assert receipt_path.read_bytes() == receipt_bytes


@pytest.mark.parametrize(
    ("dispositions", "verbatim", "expected_exit"),
    [
        ({}, "value = 2", EXIT_INCOMPLETE),
        ({"F001": {"disposition": "follow_up"}}, "value = 2", EXIT_INCOMPLETE),
        ({"F001": {"disposition": "follow_up", "rationale": " "}}, "value = 2", EXIT_INCOMPLETE),
        ({"F001": {"disposition": "invalid", "rationale": "Present."}}, "value = 2", EXIT_INVALID),
        ({"F001": {"disposition": "follow_up", "rationale": "Present."}}, "forged = 99", EXIT_ACTIONABLE),
    ],
    ids=["missing-disposition", "missing-rationale", "blank-rationale", "invalid-disposition", "forged-correct"],
)
def test_correct_verdict_does_not_override_invalid_finding_evidence(
    tmp_path,
    dispositions,
    verbatim,
    expected_exit,
):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v1')\nvalue = 2\n", encoding="utf-8")
    target = resolve_local_target(repo)
    payload = _clean_payload()
    payload["findings"] = [_finding(start=2, verbatim=verbatim, priority="P3")]
    raw = json.dumps(payload)

    result = verify_review(raw, _ctx(repo, target, raw, dispositions=dispositions))

    assert result.exit_code == expected_exit
    if expected_exit == EXIT_ACTIONABLE:
        assert result.final_disposition == "actionable"
        assert result.error is None
        assert result.receipt["unverified_follow_up_notes"] == result.receipt["findings"]
        assert result.receipt["findings"][0]["outcome"] == OUTCOME_QUOTE_MISSING
        assert result.receipt["findings"][0]["detail"] == "verbatim_not_found"
    else:
        assert result.final_disposition not in {"clean", "actionable"}
    assert result.receipt["reviewer_payload"]["overall"]["correctness"] == "correct"
    assert len(result.receipt["findings"]) == 1


# --- closeout gate / fingerprint / invalid CLI (review cycle 2) --------------


def test_failed_tests_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            tests={"commands": ["pytest"], "passed": False},
        ),
    )
    assert result.exit_code == EXIT_ACTIONABLE
    assert result.final_disposition == "actionable"
    assert "tests_failed" in (result.error or "")
    assert result.exit_code != EXIT_CLEAN


def test_failed_behavior_proof_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            behavior_proof={
                "schema_version": BEHAVIOR_PROOF_SCHEMA_VERSION,
                "source_aware": {"status": "fail"},
                "source_blind": {"status": "fail"},
            },
        ),
    )
    assert result.exit_code == EXIT_ACTIONABLE
    assert "behavior_proof.source_aware_failed" in (result.error or "")
    assert "behavior_proof.source_blind_failed" in (result.error or "")


def test_bare_passing_behavior_proof_is_incomplete(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            behavior_proof={
                "schema_version": BEHAVIOR_PROOF_SCHEMA_VERSION,
                "source_aware": {"status": "pass"},
                "source_blind": {"status": "pass", "blind_enforced": False},
            },
        ),
    )
    assert result.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_aware_clauses_missing" in (result.error or "")
    assert "behavior_proof.source_blind_clauses_missing" in (result.error or "")


def test_mismatched_behavior_proof_target_binding_is_incomplete(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    proof["source_aware"]["clauses"][0]["target_input_sha256"] = "wrong-target"
    result = verify_review(raw, _ctx(repo, target, raw, behavior_proof=proof))
    assert result.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_aware_target_binding_mismatch" in (result.error or "")


def test_blind_enforcement_requires_attestation_and_unenforced_is_rendered(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    unenforced = verify_review(raw, _ctx(repo, target, raw))
    assert unenforced.exit_code == EXIT_CLEAN
    assert unenforced.receipt["behavior_proof"]["source_blind"]["blind_enforcement"] == "declared-blind/unenforced"

    enforced_proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    enforced_proof["source_blind"]["blind_enforced"] = True
    enforced = verify_review(raw, _ctx(repo, target, raw, behavior_proof=enforced_proof))
    assert enforced.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_blind_enforced_without_attestation" in (enforced.error or "")


def test_na_blind_proof_requires_reason_but_not_blind_enforced(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    del proof["source_blind"]["blind_enforced"]
    missing_pass_boolean = verify_review(raw, _ctx(repo, target, raw, behavior_proof=proof))
    assert missing_pass_boolean.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_blind_blind_enforced_missing" in (missing_pass_boolean.error or "")

    proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    proof["source_blind"] = {"status": "n/a"}
    missing_reason = verify_review(raw, _ctx(repo, target, raw, behavior_proof=proof))
    assert missing_reason.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_blind_na_reason_empty" in (missing_reason.error or "")

    proof["source_blind"] = {
        "status": "n/a",
        "reason": "no user-visible surface",
        "blind_enforced": True,
    }
    unjustified_enforcement = verify_review(raw, _ctx(repo, target, raw, behavior_proof=proof))
    assert unjustified_enforcement.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_blind_enforced_without_attestation" in (unjustified_enforcement.error or "")


def test_unversioned_green_behavior_proof_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    del proof["schema_version"]
    result = verify_review(raw, _ctx(repo, target, raw, behavior_proof=proof))
    assert result.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof_schema_version_invalid" in (result.error or "")


def test_blind_enforcement_uses_optional_target_bound_attestation_validator(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    proof["source_blind"]["blind_enforced"] = True
    proof["source_blind"]["isolation_attestation"] = {
        "target_input_sha256": compute_target_input_fingerprint(repo, target),
        "attestation_id": "provided-by-5285",
    }
    ctx = _ctx(repo, target, raw, behavior_proof=proof)
    ctx.isolation_attestation_validator = lambda attestation, reviewed_target: (
        attestation["attestation_id"] == "provided-by-5285" and reviewed_target == target
    )
    result = verify_review(raw, ctx)
    assert result.exit_code == EXIT_CLEAN


def test_same_family_lineage_cannot_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            author=_identity(model="author-model", family="OpenAI"),
            reviewer=_identity(
                model="reviewer-model",
                family="openai",
                selection_reason="same-family-advisory",
            ),
        ),
    )
    assert result.exit_code == EXIT_ACTIONABLE
    assert "same_family_review" in (result.error or "")
    assert result.final_disposition != "clean"


def test_justified_na_tests_and_behavior_proof_can_exit_clean(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    behavior_proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    behavior_proof["source_blind"] = {
        "status": "n/a",
        "reason": "no user-visible surface",
    }
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            tests={
                "status": "n/a",
                "reason": "no automated suite for docs-only surface",
            },
            behavior_proof=behavior_proof,
        ),
    )
    assert result.exit_code == EXIT_CLEAN
    assert result.error is None


def test_missing_behavior_status_is_incomplete(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(
            repo,
            target,
            raw,
            behavior_proof={
                "schema_version": BEHAVIOR_PROOF_SCHEMA_VERSION,
                "source_aware": {"note": "present without status"},
                "source_blind": {"status": "pass"},
            },
        ),
    )
    assert result.exit_code == EXIT_INCOMPLETE
    assert "behavior_proof.source_aware_status_missing" in (result.error or "")


def test_tests_passed_without_commands_is_incomplete(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    raw = json.dumps(_clean_payload())
    result = verify_review(
        raw,
        _ctx(repo, target, raw, tests={"passed": True}),
    )
    assert result.exit_code == EXIT_INCOMPLETE
    assert "tests_commands_missing" in (result.error or "")


def test_tracked_binary_same_length_mutation_changes_fingerprint(tmp_path):
    repo = _init_repo(tmp_path)
    blob_a = b"\x00\x01\x02\x03AAAA"
    blob_b = b"\x00\x01\x02\x03BBBB"
    assert len(blob_a) == len(blob_b)
    (repo / "asset.bin").write_bytes(blob_a)
    _git(repo, "add", "asset.bin")
    _git(repo, "commit", "-q", "-m", "add binary")
    (repo / "asset.bin").write_bytes(blob_b)
    target = resolve_local_target(repo)
    assert "asset.bin" in target.changed_paths
    surface = path_surface_bytes(repo, target, "asset.bin")
    # Full-index + binary surface carries content identity, not only abbrev.
    assert b"index " in surface
    index_line = next(line for line in surface.splitlines() if line.startswith(b"index "))
    # full-index: two 40-char hex object ids separated by ".."
    assert b".." in index_line
    left, right = index_line.split(b" ", 1)[1].split(b" ")[0].split(b"..")
    assert len(left) == 40 and len(right) == 40
    assert all(c in b"0123456789abcdef" for c in left + right)
    fp1 = compute_target_input_fingerprint(repo, target)
    (repo / "asset.bin").write_bytes(blob_a)  # mutate back to committed
    # Same content as HEAD → no change surface for this path; force second
    # same-length mutation different from both prior blobs? Use third blob.
    blob_c = b"\x00\x01\x02\x03CCCC"
    (repo / "asset.bin").write_bytes(blob_c)
    target2 = resolve_local_target(repo)
    fp2 = compute_target_input_fingerprint(repo, target2)
    assert fp1 != fp2
    # Untracked path still hashes raw bytes.
    (repo / "new.bin").write_bytes(blob_a)
    target3 = resolve_local_target(repo)
    assert "new.bin" in target3.changed_paths
    untracked = path_surface_bytes(repo, target3, "new.bin")
    assert untracked == blob_a


def test_fingerprint_not_controlled_by_abbrev_formatting(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "asset.bin").write_bytes(b"\xff\xfeBINARY-DATA-01")
    _git(repo, "add", "asset.bin")
    _git(repo, "commit", "-q", "-m", "bin")
    (repo / "asset.bin").write_bytes(b"\xff\xfeBINARY-DATA-02")
    target = resolve_local_target(repo)
    fp_default = compute_target_input_fingerprint(repo, target)

    # Even if process env requests ultra-short abbrev, canonical flags win.
    calls: list[list[str]] = []
    real_run = subprocess.run

    def tracking_run(cmd, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            calls.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", tracking_run)
    # Local git config that would otherwise shrink index lines.
    _git(repo, "config", "core.abbrev", "4")
    fp_short = compute_target_input_fingerprint(repo, target)
    assert fp_short == fp_default
    # Fingerprint path uses the stable flag set.
    diff_calls = [c for c in calls if "diff" in c]
    assert any(all(flag in c for flag in CANONICAL_DIFF_ARGS) for c in diff_calls)
    surface = path_surface_bytes(repo, target, "asset.bin")
    index_line = next(line for line in surface.splitlines() if line.startswith(b"index "))
    ids = index_line.split(b" ", 1)[1].split(b" ")[0].split(b"..")
    assert all(len(part) == 40 for part in ids)


def test_load_schema_invalid_json_is_contract_error(tmp_path, monkeypatch):
    bad = tmp_path / "schemas"
    bad.mkdir()
    schema_file = bad / "code-review-findings.v1.schema.json"
    schema_file.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(
        "lu_machinery.review.review_contract.schema_path",
        lambda **_: schema_file,
    )
    with pytest.raises(ContractError, match="schema_invalid_json") as exc:
        load_schema()
    assert exc.value.exit_code == EXIT_INVALID


def _writable_hardlink(tmp_path: Path, source: Path) -> tuple[Path, Path]:
    """A hard-linked pair inside ``tmp_path``.

    Both names are on one mount, and the checkout is not written. A read-only
    checkout and a tmp directory on another mount both still run this.
    """
    import os

    packaged = tmp_path / "packaged-schema.json"
    packaged.write_bytes(source.read_bytes())
    caller = tmp_path / "caller-schema.json"
    os.link(packaged, caller)
    return packaged, caller


def test_hard_linked_packaged_schema_binds_and_a_caller_hard_link_is_refused(tmp_path, monkeypatch):
    """Defect class: a uv hard link of the packaged review schema is refused as not a regular file.

    The packaged path is read as a package resource, so the attempt reader is not
    consulted and a refusal cannot fall through to it. A caller-controlled hard
    link, including one of the same bytes, stays on that reader and is refused.
    An ordinary caller file is still read there.
    """
    from lu_machinery.agent_runtime.attempt_safe_read import AttemptReadError
    from lu_machinery.dispatcher import output_schema
    from lu_machinery.review import review_contract

    canonical = schema_path()
    assert canonical is not None
    checkout_links = canonical.stat().st_nlink
    packaged, caller = _writable_hardlink(tmp_path, canonical)
    monkeypatch.setattr(review_contract, "_packaged_review_schema", lambda: packaged)
    calls: list[Path] = []
    real = output_schema.safe_read_attempt_file

    def guard(path, **kwargs):
        calls.append(Path(path))
        if is_packaged_review_schema(Path(path)):
            raise AttemptReadError("attempt_read_link_count")
        return real(path, **kwargs)

    monkeypatch.setattr(output_schema, "safe_read_attempt_file", guard)
    assert packaged.stat().st_nlink >= 2
    assert canonical.stat().st_nlink == checkout_links
    options = output_schema.bind(str(packaged), tmp_path)
    loaded = output_schema.load(options)
    assert loaded["$id"].endswith("code-review-findings.v1.schema.json")
    assert calls == []
    with pytest.raises(ValueError, match="output schema is not a readable regular file") as refused:
        output_schema.bind(str(caller), tmp_path)
    assert isinstance(refused.value.__cause__, AttemptReadError)
    assert str(refused.value.__cause__) == "attempt_read_link_count"
    assert calls
    plain = tmp_path / "plain.json"
    plain.write_text('{"type": "object"}', encoding="utf-8")
    plain_options = output_schema.bind(str(plain), tmp_path)
    assert output_schema.load(plain_options) == {"type": "object"}


def test_load_schema_reads_hard_linked_packaged_schema_from_the_package(tmp_path, monkeypatch):
    """Defect class: a Path.read_text replacement can change the schema load_schema validates.

    The stand-in resource lives in tmp and has a second name. Refusing
    Path.read_text on it still returns the resource bytes.
    """
    from lu_machinery.review import review_contract

    canonical = schema_path()
    assert canonical is not None
    checkout_links = canonical.stat().st_nlink
    packaged, _caller = _writable_hardlink(tmp_path, canonical)
    monkeypatch.setattr(review_contract, "_packaged_review_schema", lambda: packaged)
    monkeypatch.setattr(review_contract, "schema_path", lambda **_kwargs: packaged)
    original = Path.read_text

    def refuse_packaged(self, *args, **kwargs):
        try:
            same = self.resolve() == packaged.resolve()
        except OSError:
            same = False
        if same:
            raise OSError("path read refused")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse_packaged)
    assert packaged.stat().st_nlink >= 2
    assert canonical.stat().st_nlink == checkout_links
    loaded = load_schema()
    assert loaded["$id"].endswith("code-review-findings.v1.schema.json")


def test_load_schema_unreadable_is_contract_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "lu_machinery.review.review_contract.schema_path",
        lambda **_: tmp_path / "missing-root" / "code-review-findings.v1.schema.json",
    )
    with pytest.raises(ContractError, match="schema_unavailable") as exc:
        load_schema()
    assert exc.value.exit_code == EXIT_INVALID


def test_cli_malformed_envelope_json_exits_invalid(tmp_path, capsys):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    review = tmp_path / "review.json"
    review.write_text(json.dumps(_clean_payload()), encoding="utf-8")
    labels = (
        "--scope-json",
        "--tests-json",
        "--behavior-proof-json",
        "--dispositions-json",
        "--routing-lineage-json",
    )
    for label in labels:
        args = [
            "--review-file",
            str(review),
            "--mode",
            "local",
            "--repo-root",
            str(repo),
            label,
            "{not-json",
        ]
        code = verify_review_cli.main(args)
        assert code == EXIT_INVALID, label
        err = capsys.readouterr().err
        data = json.loads(err)
        assert data["exit_code"] == EXIT_INVALID
        assert data["final_disposition"] == "invalid"
        assert "invalid_json" in data["error"]


def test_behavior_proof_state_rejects_invalid_shapes_and_bytes(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = resolve_local_target(repo)
    state_file = tmp_path / "state.json"

    state_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ContractError, match="behavior_proof_state_invalid_json") as exc:
        verify_review_cli._load_behavior_proof_state(state_file, target=target)
    assert exc.value.exit_code == EXIT_INVALID

    state_file.write_bytes(b"\xff")
    with pytest.raises(ContractError, match="behavior_proof_state_unreadable") as exc:
        verify_review_cli._load_behavior_proof_state(state_file, target=target)
    assert exc.value.exit_code == EXIT_INVALID

    state_file.write_text(
        json.dumps({"baseline": {"intended_behavior": "x"}, "behavior_proof": None}), encoding="utf-8"
    )
    with pytest.raises(ContractError, match="behavior_proof_state_incomplete"):
        verify_review_cli._load_behavior_proof_state(state_file, target=target)


def test_behavior_proof_state_checks_stable_target_identity_not_description(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "feature")
    target = resolve_commit_target(repo, "HEAD")
    proof = _full_envelope_kwargs(repo, target)["behavior_proof"]
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "baseline": {
                    "intended_behavior": "test intended behavior",
                    "target": {**asdict(target), "description": "equivalent ref display"},
                },
                "behavior_proof": proof,
            }
        ),
        encoding="utf-8",
    )
    loaded_proof, claim, _profile = verify_review_cli._load_behavior_proof_state(state_file, target=target)
    assert loaded_proof == proof
    assert claim == "test intended behavior"

    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["baseline"]["target"]["changed_paths"] = ["different.py"]
    state_file.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ContractError, match="behavior_proof_state_target_mismatch"):
        verify_review_cli._load_behavior_proof_state(state_file, target=target)

    state["baseline"]["target"] = asdict(target)
    state["behavior_proof"] = {key: value for key, value in proof.items() if key != "schema_version"}
    state_file.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ContractError, match="behavior_proof_state_schema_version_invalid"):
        verify_review_cli._load_behavior_proof_state(state_file, target=target)


def test_cli_rejects_dual_behavior_proof_sources(tmp_path, capsys):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    review = tmp_path / "review.json"
    review.write_text(json.dumps(_clean_payload()), encoding="utf-8")
    args = _cli_envelope_args(repo)
    code = verify_review_cli.main(["--review-file", str(review), *args, "--behavior-proof-json", json.dumps({})])
    assert code == EXIT_INVALID
    data = json.loads(capsys.readouterr().err)
    assert (
        data["error"]
        == "behavior_proof_source_conflict: use exactly one of --behavior-proof-json or --behavior-proof-state-file"
    )


def test_verify_review_read_review_timeout_exits_invalid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def timeout_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["gh", "issue", "view"], 60.0)

    monkeypatch.setattr(verify_review_cli, "_run", timeout_run)
    code = verify_review_cli.main(["--issue", "123", "--mode", "local", "--repo-root", "."])
    assert code == EXIT_INVALID
    err = capsys.readouterr().err
    assert "read_review_failed" in err
    assert "timed out after 60.0" in err


@pytest.fixture(autouse=True)
def _synthetic_publishing_rules(synthetic_opsec, publisher_transport, monkeypatch):
    """Use synthetic private tooling and an explicit destination for send spies."""
    monkeypatch.setenv("GH_REPO", "unit/public")


def _ukrainian_comments(head: str, *, author_models: list[str], seats: list[tuple[str, str, tuple[str, ...]]]):
    from lu_machinery.review.record_cf_verdict import build_comment

    comments = []
    for index, (family, model, coverage) in enumerate(seats):
        denominator = ("card-a", "card-b") if coverage else None
        body = build_comment(
            sha=head,
            task_id=f"seat-{family}-{index}",
            started="2026-07-16T09:00:00.000000Z",
            verdict="APPROVED",
            model=model,
            family=family,
            reply=f"VERDICT: APPROVED\n{family} seat",
            review_profile="ukrainian",
            sources_mcp_call_count=3,
            author_models=author_models,
            denominator=denominator,
            coverage=coverage or None,
        )
        comments.append(
            {
                "url": f"https://github.com/org/repo/pull/77#issuecomment-{index + 1}",
                "body": body,
                "user": {"login": "fleet"},
                "author_association": "MEMBER",
                "created_at": "2026-07-16T10:00:00Z",
                "updated_at": "2026-07-16T10:00:00Z",
            }
        )
    return comments


@pytest.mark.parametrize(
    "case",
    [
        "anthropic_author_target_freeze_both_surfaces",
        "one_seat_openai_author",
        "one_seat_google_author",
        "missing_required_seat",
        "reviewer_flags_refused",
        "findings_json_refused",
        "chunked_seat_keeps_every_contributing_comment",
        "partial_chunk_alone_not_clean",
        "red_team_chunk_excluded",
        "conflicting_denominators_refused",
    ],
)
def test_ukrainian_seat_verdicts_bind_behavior_proof_receipt(tmp_path, case, capsys):
    """A clean receipt comes from the recorded chunked seat quorum, not caller identity."""
    from lu_machinery.orchestration.integration_sweep import lookup_verdict
    from lu_machinery.review.closeout_cli import main as closeout_main
    from lu_machinery.review.review_contract import ContractError, build_ukrainian_behavior_receipt
    from tests.agent_runtime.test_review_closeout_cli import _freeze_kwargs, _git, _init_repo

    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature")
    state_file = tmp_path / "state.json"

    def run_closeout(*args: str) -> int:
        return closeout_main(["--state-file", str(state_file), *args])

    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_closeout("target", "--mode", "commit", "--repo-root", str(repo), "--commit", head) == 0
    assert run_closeout("freeze", "--review-profile", "ukrainian", *_freeze_kwargs("#12316")[1:]) == 0
    common = (
        "--status",
        "pass",
        "--command",
        ".venv/bin/python -m lu_machinery.review.closeout_cli --help",
        "--cwd",
        str(repo),
        "--exit-code",
        "0",
        "--observation",
        "command completed and printed help",
        "--evidence-ref",
        "test:ukrainian-proof",
    )
    assert run_closeout("behavior-proof", "record", "--surface", "source_aware", *common) == 0
    assert run_closeout("behavior-proof", "record", "--surface", "source_blind", *common) == 0
    state = json.loads(state_file.read_text(encoding="utf-8"))
    head = state["baseline"]["target"]["head_sha"]
    proof = state["behavior_proof"]
    author_models = ["claude-opus-5-5"]
    seats = [
        ("google", "gemini-4-neon-high", ()),
    ]
    if case == "anthropic_author_target_freeze_both_surfaces":
        author_models = ["claude-opus-5-5"]
        seats = [
            ("google", "gemini-4-neon-high", ()),
        ]
    elif case == "one_seat_openai_author":
        author_models = ["gpt-6.2-sol"]
        seats = [("google", "gemini-4-neon-high", ())]
    elif case == "one_seat_google_author":
        author_models = ["gemini-4-neon-high"]
        seats = [("anthropic", "claude-opus-5-6", ())]
    elif case == "missing_required_seat":
        author_models = ["gemini-4-neon-high"]
        seats = [("google", "gemini-4-neon-high", ())]
    elif case == "chunked_seat_keeps_every_contributing_comment":
        author_models = ["gemini-4-neon-high"]
        seats = [
            ("anthropic", "claude-opus-5-6", ("card-a",)),
            ("anthropic", "claude-opus-5-6", ("card-b",)),
        ]
    elif case == "partial_chunk_alone_not_clean":
        author_models = ["gemini-4-neon-high"]
        seats = [("anthropic", "claude-opus-5-6", ("card-a",))]
    elif case == "red_team_chunk_excluded":
        author_models = ["gemini-4-neon-high"]
        seats = [
            ("anthropic", "claude-opus-5-6", ("card-a",)),
            ("anthropic", "claude-opus-5-6", ("card-b",)),
        ]
    comments = _ukrainian_comments(head, author_models=author_models, seats=seats)
    if case == "red_team_chunk_excluded":
        from lu_machinery.review.record_cf_verdict import build_comment

        red_body = build_comment(
            sha=head,
            task_id="seat-anthropic-red",
            started="2026-07-16T09:00:00.000000Z",
            verdict="APPROVED",
            model="claude-opus-5-6",
            family="anthropic",
            reply="VERDICT: APPROVED\nred team",
            review_mode="red_team",
            review_profile="ukrainian",
            sources_mcp_call_count=3,
            author_models=author_models,
        )
        comments.append(
            {
                "url": "https://github.com/org/repo/pull/77#issuecomment-red",
                "body": red_body,
                "user": {"login": "fleet"},
                "author_association": "MEMBER",
                "created_at": "2026-07-16T10:00:00Z",
                "updated_at": "2026-07-16T10:00:00Z",
            }
        )
    elif case == "conflicting_denominators_refused":
        from lu_machinery.review.record_cf_verdict import build_comment

        comments = []
        for index, denominator in enumerate((("card-a",), ("card-b",))):
            body = build_comment(
                sha=head,
                task_id=f"seat-anthropic-{index}",
                started="2026-07-16T09:00:00.000000Z",
                verdict="APPROVED",
                model="claude-opus-5-6",
                family="anthropic",
                reply="VERDICT: APPROVED\nanthropic seat",
                review_profile="ukrainian",
                sources_mcp_call_count=3,
                author_models=["gemini-4-neon-high"],
                denominator=denominator,
                coverage=denominator,
            )
            comments.append(
                {
                    "url": f"https://github.com/org/repo/pull/77#issuecomment-{index + 1}",
                    "body": body,
                    "user": {"login": "fleet"},
                    "author_association": "MEMBER",
                    "created_at": "2026-07-16T10:00:00Z",
                    "updated_at": "2026-07-16T10:00:00Z",
                }
            )

    if case in {"reviewer_flags_refused", "findings_json_refused"}:
        review_file = tmp_path / "review.json"
        review_file.write_text('{"schema_version":"code-review-findings.v1","findings":[]}\n', encoding="utf-8")
        argv = [
            "--review-file",
            str(review_file),
            "--mode",
            "commit",
            "--commit",
            head,
            "--repo-root",
            str(repo),
            "--behavior-proof-state-file",
            str(state_file),
            "--tests-json",
            '{"commands":["pytest"],"passed":true}',
        ]
        if case == "reviewer_flags_refused":
            argv.extend(
                ["--reviewer-model", "gpt-6.1-sol", "--reviewer-family", "openai", "--reviewer-harness", "codex"]
            )
        code = verify_review_cli.main(argv)
        assert code == EXIT_INVALID
        err = capsys.readouterr().err
        if case == "reviewer_flags_refused":
            assert "ukrainian_behavior_proof_refuses_reviewer_flags" in err
        else:
            assert "ukrainian_behavior_proof_refuses_review_file" in err
        return

    def build():
        return build_ukrainian_behavior_receipt(
            behavior_proof=proof,
            frozen_intended_behavior=state["baseline"]["intended_behavior"],
            comments=comments,
            authenticated_login="fleet",
            head_sha=head,
            author_attributions=[{"model": model, "harness": "claude"} for model in author_models],
            target=state["baseline"]["target"],
            input_sha256=proof["source_aware"]["clauses"][0]["target_input_sha256"],
            issue_ref="#12316",
            scope={"owner_boundary": "repo root"},
            tests={"commands": ["pytest"], "passed": True},
        )

    if case in {"missing_required_seat", "partial_chunk_alone_not_clean", "conflicting_denominators_refused"}:
        with pytest.raises(ContractError):
            build()
        if case == "conflicting_denominators_refused":
            from lu_machinery.orchestration.integration_sweep import contributing_ukrainian_chunks

            refused = contributing_ukrainian_chunks(comments, head, "fleet", learner_content=True)["refused"]
            assert refused in {"unknown", "denominator-mismatch"}
        return

    receipt = build()
    assert "reviewer" not in receipt and "reviewer_payload" not in receipt
    assert receipt["review_profile"] == "ukrainian"
    assert receipt["behavior_proof"]["source_aware"]["status"] == "pass"
    assert receipt["behavior_proof"]["source_blind"]["status"] == "pass"
    assert receipt["final_disposition"] == "clean"
    recorded = [chunk["comment_url"] for seat in receipt["ukrainian_seat_verdicts"] for chunk in seat["chunks"]]
    counted = [comment for comment in comments if "issuecomment-red" not in comment["url"]]
    assert recorded == [comment["url"] for comment in counted]
    if case in {"anthropic_author_target_freeze_both_surfaces", "one_seat_openai_author"}:
        assert [seat["family"] for seat in receipt["ukrainian_seat_verdicts"]] == ["google"]
    elif case == "one_seat_google_author":
        assert [seat["family"] for seat in receipt["ukrainian_seat_verdicts"]] == ["anthropic"]
    elif case == "red_team_chunk_excluded":
        assert [seat["family"] for seat in receipt["ukrainian_seat_verdicts"]] == ["anthropic"]
        assert receipt["ukrainian_seat_verdicts"][0]["denominator"] == ["card-a", "card-b"]
        assert "https://github.com/org/repo/pull/77#issuecomment-red" not in recorded
    else:
        assert len(receipt["ukrainian_seat_verdicts"][0]["chunks"]) == 2
        winner = lookup_verdict(comments, head, "fleet", learner_content=True)
        assert winner.state == "APPROVED"
        assert winner.task in {"seat-anthropic-0", "seat-anthropic-1"}


@pytest.mark.parametrize(
    ("case", "author_models", "author_harnesses", "seats", "expected_family", "expected_refusal"),
    [
        (
            "pair_openai_google_opus_ok",
            ["gpt-6.2-sol", "gemini-4-neon-high"],
            ["codex", "agy"],
            [("anthropic", "claude-opus-5-6", ("card-a",)), ("anthropic", "claude-opus-5-6", ("card-b",))],
            "anthropic",
            None,
        ),
        (
            "pair_openai_anthropic_gemini_ok",
            ["gpt-6.2-sol", "claude-opus-5-5"],
            ["codex", "claude"],
            [("google", "gemini-4-neon-high", ("card-a",)), ("google", "gemini-4-neon-high", ("card-b",))],
            "google",
            None,
        ),
        (
            "pair_google_anthropic_refused_with_reason",
            ["gemini-4-neon-high", "claude-opus-5-5"],
            ["agy", "claude"],
            [("anthropic", "claude-opus-5-6", ("card-a",)), ("anthropic", "claude-opus-5-6", ("card-b",))],
            None,
            "no-independent-ukrainian-seat",
        ),
        (
            "pair_author_family_approval_refused",
            ["gpt-6.2-sol", "gemini-4-neon-high"],
            ["codex", "agy"],
            [("google", "gemini-4-neon-high", ("card-a",)), ("google", "gemini-4-neon-high", ("card-b",))],
            None,
            "needs-seat",
        ),
        (
            "pair_incomplete_coverage_refused",
            ["gpt-6.2-sol", "gemini-4-neon-high"],
            ["codex", "agy"],
            [("anthropic", "claude-opus-5-6", ("card-a",))],
            None,
            "needs-coverage",
        ),
        (
            "pair_stale_head_refused",
            ["gpt-6.2-sol", "gemini-4-neon-high"],
            ["codex", "agy"],
            [("anthropic", "claude-opus-5-6", ("card-a",)), ("anthropic", "claude-opus-5-6", ("card-b",))],
            None,
            "CF-stale",
        ),
        (
            "all_three_authors_refused_with_reason",
            ["gpt-6.2-sol", "gemini-4-neon-high", "claude-opus-5-5"],
            ["codex", "agy", "claude"],
            [("anthropic", "claude-opus-5-6", ("card-a",)), ("anthropic", "claude-opus-5-6", ("card-b",))],
            None,
            "no-independent-ukrainian-seat",
        ),
        (
            "pair_with_unresolved_attribution_refused",
            ["gpt-6.2-sol", "gemini-4-neon-high"],
            ["codex", "agy"],
            [("anthropic", "claude-opus-5-6", ())],
            None,
            "needs-seat",
        ),
    ],
)
def test_ukrainian_behavior_proof_reader_multifamily_quorum(
    tmp_path, case, author_models, author_harnesses, seats, expected_family, expected_refusal
):
    """Defect class: multi-family authorship makes the Ukrainian quorum unsatisfiable."""
    from lu_machinery.orchestration.integration_sweep import contributing_ukrainian_chunks
    from lu_machinery.review.closeout_cli import main as closeout_main
    from lu_machinery.review.record_cf_verdict import build_comment
    from lu_machinery.review.review_contract import ContractError, build_ukrainian_behavior_receipt
    from tests.agent_runtime.test_review_closeout_cli import _freeze_kwargs, _git, _init_repo

    repo = _init_repo(tmp_path)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature")
    state_file = tmp_path / "state.json"

    def run_closeout(*args: str) -> int:
        return closeout_main(["--state-file", str(state_file), *args])

    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_closeout("target", "--mode", "commit", "--repo-root", str(repo), "--commit", head) == 0
    assert run_closeout("freeze", "--review-profile", "ukrainian", *_freeze_kwargs("#1906")[1:]) == 0
    common = (
        "--status",
        "pass",
        "--command",
        ".venv/bin/python -m lu_machinery.review.closeout_cli --help",
        "--cwd",
        str(repo),
        "--exit-code",
        "0",
        "--observation",
        "command completed and printed help",
        "--evidence-ref",
        "test:ukrainian-multifamily-proof",
    )
    assert run_closeout("behavior-proof", "record", "--surface", "source_aware", *common) == 0
    assert run_closeout("behavior-proof", "record", "--surface", "source_blind", *common) == 0
    state = json.loads(state_file.read_text(encoding="utf-8"))
    proof = state["behavior_proof"]

    comment_head = ("0" * 40 if head != "0" * 40 else "1" * 40) if case == "pair_stale_head_refused" else head
    comments = _ukrainian_comments(comment_head, author_models=author_models, seats=seats)
    if case == "pair_with_unresolved_attribution_refused":
        bare_body = build_comment(
            sha=head,
            task_id="seat-anthropic-bare",
            started="2026-07-16T09:00:01.000000Z",
            verdict="APPROVED",
            model="claude-opus-5-6",
            family="anthropic",
            reply="VERDICT: APPROVED\nanthropic seat",
            review_profile="ukrainian",
            sources_mcp_call_count=3,
        )
        comments.append(
            {
                "url": "https://github.com/org/repo/pull/77#issuecomment-bare",
                "body": bare_body,
                "user": {"login": "fleet"},
                "author_association": "MEMBER",
                "created_at": "2026-07-16T10:00:01Z",
                "updated_at": "2026-07-16T10:00:01Z",
            }
        )

    attributions = [
        {"model": model, "harness": harness}
        for model, harness in zip(author_models, author_harnesses, strict=True)
    ]

    if expected_refusal is not None:
        provenance = contributing_ukrainian_chunks(comments, head, "fleet", learner_content=True)
        assert provenance["refused"] == expected_refusal
        with pytest.raises(ContractError, match=f"ukrainian_seat_quorum_refused:{expected_refusal}"):
            build_ukrainian_behavior_receipt(
                behavior_proof=proof,
                frozen_intended_behavior=state["baseline"]["intended_behavior"],
                comments=comments,
                authenticated_login="fleet",
                head_sha=head,
                author_attributions=attributions,
                target=state["baseline"]["target"],
                input_sha256=proof["source_aware"]["clauses"][0]["target_input_sha256"],
                issue_ref="#1906",
                scope={"owner_boundary": "repo root"},
                tests={"commands": ["pytest"], "passed": True},
            )
        return

    receipt = build_ukrainian_behavior_receipt(
        behavior_proof=proof,
        frozen_intended_behavior=state["baseline"]["intended_behavior"],
        comments=comments,
        authenticated_login="fleet",
        head_sha=head,
        author_attributions=attributions,
        target=state["baseline"]["target"],
        input_sha256=proof["source_aware"]["clauses"][0]["target_input_sha256"],
        issue_ref="#1906",
        scope={"owner_boundary": "repo root"},
        tests={"commands": ["pytest"], "passed": True},
    )
    assert receipt["review_profile"] == "ukrainian"
    assert receipt["final_disposition"] == "clean"
    assert [seat["family"] for seat in receipt["ukrainian_seat_verdicts"]] == [expected_family]
    assert receipt["ukrainian_seat_verdicts"][0]["denominator"] == ["card-a", "card-b"]
    assert len(receipt["ukrainian_seat_verdicts"][0]["chunks"]) == 2


def test_ukrainian_behavior_proof_cli_writes_receipt_from_pr_comments(tmp_path, monkeypatch):
    """A receipt built by the CLI from REST comments must pass the lifecycle ledger unchanged."""
    from lu_machinery.review.closeout_cli import main as closeout_main
    from tests.agent_runtime.test_review_closeout_cli import _freeze_kwargs, _git, _init_repo
    from tests.orchestration.test_task_lifecycle import NOW, _body, _ledger, _observation

    repo = _init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", "https://github.com/org/repo.git")
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature\n\nX-Agent: claude/claude-opus-5-5")
    state_file = tmp_path / "state.json"

    def run_closeout(*args: str) -> int:
        return closeout_main(["--state-file", str(state_file), *args])

    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_closeout("target", "--mode", "commit", "--repo-root", str(repo), "--commit", head) == 0
    assert run_closeout("freeze", "--review-profile", "ukrainian", *_freeze_kwargs("#12316")[1:]) == 0
    common = (
        "--status",
        "pass",
        "--command",
        ".venv/bin/python -m lu_machinery.review.closeout_cli --help",
        "--cwd",
        str(repo),
        "--exit-code",
        "0",
        "--observation",
        "command completed and printed help",
        "--evidence-ref",
        "test:ukrainian-proof",
    )
    assert run_closeout("behavior-proof", "record", "--surface", "source_aware", *common) == 0
    assert run_closeout("behavior-proof", "record", "--surface", "source_blind", *common) == 0
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["target_args"]["pr"] = 77
    state_file.write_text(json.dumps(state), encoding="utf-8")
    head = state["baseline"]["target"]["head_sha"]
    comments = _ukrainian_comments(
        head,
        author_models=["claude-opus-5-5"],
        seats=[
            ("google", "gemini-4-neon-high", ()),
        ],
    )

    rest_comments = [
        {**comment, "url": f"https://api.github.com/repos/org/repo/issues/comments/{index}", "html_url": comment["url"]}
        for index, comment in enumerate(comments, start=1)
    ]

    def fake_github(request, **kwargs):
        assert kwargs["cwd"] == repo
        if request.verb == "read-identity":
            payload = {"login": "fleet"}
        else:
            assert request.verb == "read-comments"
            assert request.fields == {"repo": "org/repo", "number": 77, "paginate": True, "slurp": True}
            payload = [rest_comments]
        return subprocess.CompletedProcess(request.verb, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("lu_machinery.publish.github.request_run", fake_github)
    monkeypatch.chdir(tmp_path)
    printed_out = StringIO()
    with redirect_stdout(printed_out):
        assert closeout_main(["--state-file", "state.json", "behavior-proof", "receipt"]) == 0
    printed = json.loads(printed_out.getvalue())
    assert Path(printed["receipt_path"]).is_absolute()
    receipt_path = Path(printed["receipt_path"])
    assert receipt_path == (tmp_path / "state.ukrainian-behavior-proof-receipt.json").resolve()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["review_profile"] == "ukrainian"
    assert "reviewer" not in receipt and "reviewer_payload" not in receipt
    assert receipt["behavior_proof"]["source_aware"]["status"] == "pass"
    assert receipt["behavior_proof"]["source_blind"]["status"] == "pass"
    assert receipt["target"]["head_sha"] == head
    assert {seat["family"] for seat in receipt["ukrainian_seat_verdicts"]} == {"google"}

    ledger = {**_ledger(behavior_proof=True), "author_family": "claude"}
    for comment, family in zip(comments, ("google",), strict=True):
        ledger, _ = task_lifecycle.add_evidence(
            ledger, ac_id="AC-REVIEW", evidence_type="review", summary="Seat approved",
            url=comment["url"], commit=head, recorded_at=NOW,
            details={"author_family": "claude", "reviewer_family": family, "verdict": "pass"},
        )
    ledger, _ = task_lifecycle.add_evidence(
        ledger, ac_id="AC-IMPL", evidence_type="behavior_proof", summary="CLI receipt",
        url=None, commit=head, recorded_at=NOW,
        details={"behavior_proof_receipt": {
            **printed, "input_sha256": receipt["target"]["input_sha256"], "target_sha": head,
        }},
    )
    observation = _observation(_body())
    observation["github"]["pr"]["head_sha"] = head
    observation["github"]["comments"] = comments
    observation["github"]["authenticated_login"] = "fleet"
    result = task_lifecycle.evaluate(ledger, observation)
    assert "behavior_proof" in result["valid_evidence"].get("AC-IMPL", set()), result["hard_blockers"]


def test_pr_merged_base_commits_without_trailers_attribute_only_own_commits(tmp_path):
    """A stale base..head range that merged the base does not treat those commits as authorship.

    The base is the merge's first parent, which is the recorded shape when a
    branch is merged onto an updated base. An untrailered commit the PR itself
    authored still fails closed, including after a later trailered commit has
    landed on the default branch and that tip would otherwise exclude the
    whole range.
    """
    from lu_machinery.review.closeout_cli import CloseoutStateError, _proof_author_attributions
    from tests.agent_runtime.test_review_closeout_cli import _git, _init_repo

    repo = _init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", "https://github.com/org/repo.git")
    root = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "app.py").write_text("print('base')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "base squash without a trailer")
    base_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", base_tip)
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(repo, "checkout", "-q", "-b", "feature", root)
    (repo / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "pr author\n\nX-Agent: claude/claude-opus-5-5")
    author = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "--detach", base_tip)
    _git(repo, "merge", "-q", "--no-ff", author, "-m", "merge pr onto base\n\nX-Agent: codex/gpt-6.1-sol")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(repo, "rev-parse", f"{head}^1").stdout.strip() == base_tip
    assert _git(repo, "rev-parse", f"{head}^2").stdout.strip() == author
    raw = set(_git(repo, "rev-list", f"{root}..{head}").stdout.split())
    assert {base_tip, author, head} <= raw

    def attribute(head_sha: str) -> list[dict[str, str]]:
        return _proof_author_attributions(
            repo,
            {"base_sha": root, "head_sha": head_sha, "base_ref_name": "main"},
            base_branch="main",
        )

    assert attribute(head) == [
        {"model": "claude-opus-5-5", "harness": "claude"},
        {"model": "gpt-6.1-sol", "harness": "codex"},
    ]

    (repo / "feature.py").write_text("value = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "pr commit without a trailer")
    untrailered = _git(repo, "rev-parse", "HEAD").stdout.strip()
    with pytest.raises(CloseoutStateError, match="ukrainian_behavior_proof_author_trailer_missing"):
        attribute(untrailered)

    (repo / "feature.py").write_text("value = 3\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "later trailered commit\n\nX-Agent: claude/claude-opus-5-5")
    landed = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", landed)
    assert _git(repo, "merge-base", "--is-ancestor", landed, "refs/remotes/origin/main").returncode == 0
    assert _git(repo, "rev-list", f"{root}..{landed}", f"^{landed}").stdout.strip() == ""
    with pytest.raises(CloseoutStateError, match="ukrainian_behavior_proof_author_trailer_missing"):
        attribute(landed)


from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots", "github_command_boundary")


def test_issue_review_skips_comments_of_outside_authors(monkeypatch):
    """Defect class: the review is read from a comment that no project member wrote."""
    comments = [{"body": "ours", "authorAssociation": "MEMBER"}, {"body": "theirs", "authorAssociation": "NONE"}]
    monkeypatch.setattr(verify_review_cli, "_run", lambda cmd: json.dumps({"comments": comments}))
    assert verify_review_cli._read_review(7, False, None) == "ours"
