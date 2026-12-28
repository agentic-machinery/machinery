"""Tests for repeat-review packet generation (machinery#3908, point 2 / AC-03).

Defect classes covered:
- PR #3862 false-approval defect: a delta-only repeat review missing the enclosing function and
  external data producer (`session_streams/store.py`) that proves a repair condition is impossible.
- Plain-diff noise defect: `git diff prev..head` pulling unrelated `main` commits into repeat reviews.
- Missing fallback defects: cutting a repeat diff when `main` touched a PR file, a conflict merge
  occurred, the repair added files, the repair exceeded half of R1's changed lines, the previous
  round was incomplete/BLOCKED/missing/withheld, or a protection boundary changed.
- Untouched/contested finding loss: dropping or mis-locating findings whose lines were untouched or
  shifted in R2.
- Monolith bloat and read-only brief wording rejection.
- CLI read-only contract and fail-closed input handling (`closeout_cli repeat-packet`).
"""

from __future__ import annotations

import io
import json
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.review import closeout_cli
from lu_machinery.review.repair_round import (
    FALLBACK_ADDED_FILES,
    FALLBACK_CONFLICT_RESOLUTION,
    FALLBACK_GREW_OVER_HALF,
    FALLBACK_INCOMPLETE_PREVIOUS,
    FALLBACK_MAIN_TOUCHED_PR,
    FALLBACK_PROTECTION_BOUNDARY,
    REPEAT_PACKET_SCHEMA,
    build_repeat_review_packet,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        env=sanitized_git_env(),
        timeout=30,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "trunk")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base commit")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, updates: dict[str, str], message: str) -> str:
    for rel, content in updates.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _findings_reply(
    findings: list[dict[str, Any]],
    *,
    correctness: str = "incorrect",
    review_complete: bool = True,
    explanation: str = "Changes requested.",
) -> str:
    return json.dumps(
        {
            "schema_version": "code-review-findings.v1",
            "overall": {
                "correctness": correctness,
                "confidence": 0.9,
                "review_complete": review_complete,
                "explanation": explanation,
            },
            "findings": findings,
        }
    )


def _sample_finding(
    fid: str = "F1",
    *,
    priority: str = "P1",
    path: str = "pkg/service.py",
    start_line: int = 5,
    title: str = "Defect in service",
    body: str = "Detailed explanation of the defect.",
    why_wrong: str = "Breaks acceptance criterion.",
    verbatim: str = "    return None",
    smallest_fix: str = "Return the real value.",
) -> dict[str, Any]:
    return {
        "id": fid,
        "title": title,
        "body": body,
        "priority": priority,
        "confidence": 0.92,
        "category": "correctness",
        "location": {"path": path, "start_line": start_line, "end_line": start_line, "claim_type": "present"},
        "verbatim": verbatim,
        "why_wrong": why_wrong,
        "smallest_fix": smallest_fix,
        "sources": ["none"],
        "trigger": {
            "actor": "caller",
            "entry_point": "entry",
            "producer": "store",
            "consequence": "wrong state",
        },
        "origin": {"kind": "new", "outside_obligation": None},
    }


def test_pr3862_repeat_packet_surfaces_enclosing_function_and_session_streams_store_data_source(tmp_path: Path) -> None:
    """Defect class: #3862 false approval where a repair looked right in session_streams_router.py while the fault lay in session_streams/store.py."""
    store_code = (
        "class SessionStreamStore:\n"
        "    # stream_leases table has CHECK (state IN ('active', 'released'));\n"
        "    # TTL-expired leases stay 'active' with a past expires_at.\n"
        "    def list_remote_projections(self) -> list[dict[str, str]]:\n"
        "        return [{'stream_id': 'epic:7994', 'state': 'active', 'expires_at': '2026-01-01T00:00:00Z'}]\n"
    )
    router_base = (
        "from pkg.session_streams.store import SessionStreamStore\n\n"
        "def _store(ctx) -> SessionStreamStore:\n"
        "    return ctx.store\n\n"
        "def _build_coordinators(ctx):\n"
        "    leases = {row['stream_id']: row for row in _store(ctx).list_remote_projections()}\n"
        "    return leases\n\n"
        "def coordinators_endpoint(ctx):\n"
        "    return _build_coordinators(ctx)\n"
    )
    filler = "".join(f"    x_{i} = {i}\n" for i in range(60))
    router_r1 = (
        "from pkg.session_streams.store import SessionStreamStore\n\n"
        "def _store(ctx) -> SessionStreamStore:\n"
        "    return ctx.store\n\n"
        "def _build_coordinators(ctx):\n"
        "    leases = {row['stream_id']: row for row in _store(ctx).list_remote_projections()}\n"
        f"{filler}"
        "    lease = leases.get('epic:7994', {})\n"
        "    turn = None\n"
        "    ended_turn = bool(turn is not None)\n"
        "    owner_state = 'ended_without_successor' if ended_turn else 'resting'\n"
        "    return {'owner_state': owner_state}\n\n"
        "def coordinators_endpoint(ctx):\n"
        "    return _build_coordinators(ctx)\n"
    )
    router_r2 = router_r1.replace(
        "    ended_turn = bool(turn is not None)\n",
        "    ended_turn = bool(turn is not None or (turn is None and lease.get('state') in ('released', 'expired')))\n",
    )
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/session_streams/__init__.py": "",
            "pkg/session_streams/store.py": store_code,
            "pkg/api/__init__.py": "",
            "pkg/api/session_streams_router.py": router_base,
            "pkg/api/dashboards.html": "<div>v1</div>\n" * 40,
        },
    )
    _git(repo, "checkout", "-q", "-b", "feature/owners")
    r1_head = _commit_files(
        repo,
        {
            "pkg/api/session_streams_router.py": router_r1,
            "pkg/api/dashboards.html": "<div>owners-v2</div>\n" * 40,
        },
        "Fleet Owners panel R1",
    )
    r2_head = _commit_files(
        repo,
        {"pkg/api/session_streams_router.py": router_r2},
        "Address PR #3862 review finding F1",
    )
    f1 = _sample_finding(
        "F1",
        priority="P1",
        path="pkg/api/session_streams_router.py",
        start_line=70,
        title="Ended native driver shown as resting",
        body="When a native driver lease is released or expires, owner_state falls through to resting.",
        verbatim="    owner_state = 'ended_without_successor' if ended_turn else 'resting'",
    )
    packet = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_head,
        prev_reply=_findings_reply([f1]),
        dispositions={"F1": {"label": "fixed", "evidence": "checked lease.state released/expired"}},
    )

    assert packet["schema_version"] == REPEAT_PACKET_SCHEMA
    assert packet["mode"] == "delta"
    assert packet["fallback_reasons"] == []
    # Full file manifest includes untouched dashboard file from R1.
    assert "pkg/api/dashboards.html" in packet["files"]
    assert "pkg/api/session_streams_router.py" in packet["files"]
    # Open finding F1 is carried in full with its whole enclosing function at HEAD.
    assert [f["id"] for f in packet["open_findings"]] == ["F1"]
    assert packet["open_findings"][0]["author_disposition"]["label"] == "fixed"
    assert len(packet["enclosing_sections"]) == 1
    assert packet["enclosing_sections"][0]["symbol"] == "_build_coordinators"
    assert "lease.get('state') in ('released', 'expired')" in packet["enclosing_sections"][0]["code"]
    # Changed function lists both its caller and the external data producer in session_streams/store.py.
    assert len(packet["changed_functions"]) == 1
    cf = packet["changed_functions"][0]
    assert cf["symbol"] == "_build_coordinators"
    assert any(c["path"] == "pkg/api/session_streams_router.py" for c in cf["callers"])
    assert any(
        ds["path"] == "pkg/session_streams/store.py" and ds["symbol"] == "SessionStreamStore.list_remote_projections"
        for ds in cf["data_sources"]
    )
    assert "`pkg/session_streams/store.py` (SessionStreamStore.list_remote_projections:4)" in packet["brief_section"]
    assert f"Packet target: {base_sha}..{r2_head}" in packet["brief_section"]


def test_clean_main_merge_uses_range_diff_and_excludes_unrelated_main_commits(tmp_path: Path) -> None:
    """Defect class: plain git diff prev..head pulling unrelated base-branch commits into a repeat review."""
    app_lines = ["def compute(x: int) -> int:\n"] + [f"    v_{i} = x + {i}\n" for i in range(40)] + ["    return v_0\n"]
    repo, _base = _init_repo(
        tmp_path,
        {
            "pkg/app.py": "def compute(x: int) -> int:\n    return 0\n",
            "pkg/unrelated.py": "BASE = 1\n",
        },
    )
    _git(repo, "checkout", "-q", "-b", "feature/work")
    r1_head = _commit_files(repo, {"pkg/app.py": "".join(app_lines)}, "R1 feature")

    # Advance trunk with a large unrelated commit that does not touch pkg/app.py.
    _git(repo, "checkout", "-q", "trunk")
    huge_unrelated = "".join(f"UNRELATED_CONSTANT_{i} = 'noise_payload_{i}'\n" for i in range(300))
    trunk_tip = _commit_files(repo, {"pkg/unrelated.py": huge_unrelated}, "Large unrelated main commit")

    _git(repo, "checkout", "-q", "feature/work")
    _git(repo, "merge", "-q", "--no-ff", "trunk", "-m", "Merge trunk cleanly")
    app_lines[-1] = "    return v_39\n"
    r2_head = _commit_files(repo, {"pkg/app.py": "".join(app_lines)}, "Fix return value")

    f1 = _sample_finding("F1", path="pkg/app.py", start_line=42, verbatim="    return v_0")
    packet = build_repeat_review_packet(
        repo, base=trunk_tip, prev_head=r1_head, head=r2_head, prev_reply=_findings_reply([f1])
    )
    plain_diff = _git(repo, "diff", "--no-renames", r1_head, r2_head)

    assert packet["mode"] == "delta"
    assert packet["fallback_reasons"] == []
    assert packet["main_touched_pr_files"] == []
    assert "UNRELATED_CONSTANT_150" in plain_diff
    assert "UNRELATED_CONSTANT_150" not in packet["brief_section"]
    assert "pkg/unrelated.py" not in packet["files"]
    assert len(packet["brief_section"]) < len(plain_diff)


def test_main_touching_pr_file_forces_full_diff_fallback(tmp_path: Path) -> None:
    """Defect class: silently cutting a repeat diff after main modified a file of the PR."""
    repo, _base = _init_repo(tmp_path, {"pkg/app.py": "A = 1\n" + "\n" * 20 + "B = 2\n"})
    _git(repo, "checkout", "-q", "-b", "feature/overlap")
    r1_head = _commit_files(repo, {"pkg/app.py": "A = 1\n" + "\n" * 20 + "B = 20\n"}, "R1 change bottom")

    _git(repo, "checkout", "-q", "trunk")
    trunk_tip = _commit_files(repo, {"pkg/app.py": "A = 10\n" + "\n" * 20 + "B = 2\n"}, "Main change top")

    _git(repo, "checkout", "-q", "feature/overlap")
    _git(repo, "merge", "-q", "trunk", "-m", "Merge trunk into PR")
    r2_head = _commit_files(repo, {"pkg/app.py": "A = 10\n" + "\n" * 20 + "B = 21\n"}, "R2 fix")

    f1 = _sample_finding("F1", path="pkg/app.py", start_line=22)
    packet = build_repeat_review_packet(
        repo, base=trunk_tip, prev_head=r1_head, head=r2_head, prev_reply=_findings_reply([f1])
    )

    assert packet["mode"] == "full"
    assert FALLBACK_MAIN_TOUCHED_PR in packet["fallback_reasons"]
    assert packet["main_touched_pr_files"] == ["pkg/app.py"]


def test_conflict_merge_between_rounds_forces_full_diff_fallback(tmp_path: Path) -> None:
    """Defect class: cutting a repeat diff after a merge conflict resolution occurred."""
    repo, _base = _init_repo(tmp_path, {"pkg/app.py": "VALUE = 1\n"})
    _git(repo, "checkout", "-q", "-b", "feature/conflict")
    r1_head = _commit_files(repo, {"pkg/app.py": "VALUE = 2\n"}, "R1 change")

    _git(repo, "checkout", "-q", "trunk")
    trunk_tip = _commit_files(repo, {"pkg/app.py": "VALUE = 3\n"}, "Main conflicting change")

    _git(repo, "checkout", "-q", "feature/conflict")
    merge = subprocess.run(
        ["git", "merge", "trunk"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=sanitized_git_env(),
        check=False,
        timeout=30,
    )
    assert merge.returncode != 0
    (repo / "pkg/app.py").write_text("VALUE = 4\n", encoding="utf-8")
    _git(repo, "add", "pkg/app.py")
    _git(repo, "commit", "-q", "-m", "Resolve merge conflict")
    r2_head = _git(repo, "rev-parse", "HEAD")

    f1 = _sample_finding("F1", path="pkg/app.py", start_line=1)
    packet = build_repeat_review_packet(
        repo, base=trunk_tip, prev_head=r1_head, head=r2_head, prev_reply=_findings_reply([f1])
    )

    assert packet["mode"] == "full"
    assert FALLBACK_CONFLICT_RESOLUTION in packet["fallback_reasons"]
    assert r2_head in packet["conflict_commits"]


def test_repair_adding_file_forces_full_diff_fallback(tmp_path: Path) -> None:
    """Defect class: cutting a repeat diff when the repair adds files outside R1's file set."""
    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "def f():\n    return 1\n"})
    _git(repo, "checkout", "-q", "-b", "feature/addfile")
    r1_head = _commit_files(repo, {"pkg/app.py": "def f():\n    return 2\n"}, "R1")
    r2_head = _commit_files(
        repo,
        {"pkg/app.py": "def f():\n    return 3\n", "pkg/extra.py": "EXTRA = 1\n"},
        "R2 adds extra.py",
    )
    packet = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_head,
        prev_reply=_findings_reply([_sample_finding("F1", path="pkg/app.py", start_line=2)]),
    )

    assert packet["mode"] == "full"
    assert FALLBACK_ADDED_FILES in packet["fallback_reasons"]
    assert packet["added_files"] == ["pkg/extra.py"]


def test_repair_exceeding_half_of_previous_lines_forces_full_diff_fallback(tmp_path: Path) -> None:
    """Defect class: cutting a repeat diff when the repair exceeds 50% of R1's changed lines."""
    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "INIT = 0\n"})
    _git(repo, "checkout", "-q", "-b", "feature/grow")
    r1_body = "INIT = 0\n" + "".join(f"V_{i} = {i}\n" for i in range(20))
    r1_head = _commit_files(repo, {"pkg/app.py": r1_body}, "R1 20 added lines")

    # Exactly 10 lines added (50% of 20) must stay delta.
    r2_half = r1_body + "".join(f"H_{i} = {i}\n" for i in range(10))
    r2_half_head = _commit_files(repo, {"pkg/app.py": r2_half}, "R2 exact 50% growth")
    pkt_half = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_half_head,
        prev_reply=_findings_reply([_sample_finding("F1", path="pkg/app.py", start_line=5)]),
    )
    assert pkt_half["mode"] == "delta"
    assert FALLBACK_GREW_OVER_HALF not in pkt_half["fallback_reasons"]

    # 11 lines added (> 50% of 20) must force full diff.
    r2_over = r1_body + "".join(f"H_{i} = {i}\n" for i in range(11))
    r2_over_head = _commit_files(repo, {"pkg/app.py": r2_over}, "R2 >50% growth")
    pkt_over = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_over_head,
        prev_reply=_findings_reply([_sample_finding("F1", path="pkg/app.py", start_line=5)]),
    )
    assert pkt_over["mode"] == "full"
    assert FALLBACK_GREW_OVER_HALF in pkt_over["fallback_reasons"]


@pytest.mark.parametrize(
    ("label", "reply"),
    [
        ("missing_reply", None),
        ("invalid_json", "not json at all"),
        ("review_incomplete_flag", _findings_reply([], review_complete=False)),
        ("blocked_uncertain", _findings_reply([], correctness="uncertain", review_complete=True)),
        (
            "prose_incomplete",
            _findings_reply([], explanation="I could not complete the full review due to timeout."),
        ),
        (
            "withheld_nonzero",
            "### Cross-family review\nVERDICT: CHANGES_REQUESTED\n\nWithheld findings: 2\nFindings are held privately.\n"
            "<!-- cf-verdict v1 sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa task=r1 started=2026-12-27T00:00:00Z verdict=CHANGES_REQUESTED model=m family=google effort=high -->",
        ),
    ],
)
def test_incomplete_blocked_missing_or_withheld_previous_round_forces_full_diff_fallback(
    tmp_path: Path, label: str, reply: str | None
) -> None:
    """Defect class: cutting a repeat diff when the earlier round was incomplete, BLOCKED, missing, or withheld findings."""
    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "A = 1\n" + "".join(f"X_{i} = {i}\n" for i in range(12))})
    _git(repo, "checkout", "-q", "-b", "feature/incomp")
    r1_head = _commit_files(repo, {"pkg/app.py": "A = 2\n" + "".join(f"X_{i} = {i + 1}\n" for i in range(12))}, "R1")
    r2_head = _commit_files(repo, {"pkg/app.py": "A = 3\n" + "".join(f"X_{i} = {i + 1}\n" for i in range(12))}, "R2")

    pkt = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=reply)
    assert pkt["mode"] == "full", label
    assert FALLBACK_INCOMPLETE_PREVIOUS in pkt["fallback_reasons"], label
    assert pkt["prev_complete"] is False, label


def test_withheld_zero_approved_previous_round_counts_as_complete(tmp_path: Path) -> None:
    """Defect class: falsely treating a zero-finding APPROVED withheld marker as incomplete in a repair round."""
    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "A = 1\n" + "".join(f"X_{i} = {i}\n" for i in range(10))})
    _git(repo, "checkout", "-q", "-b", "feature/approved-repair")
    r1_head = _commit_files(repo, {"pkg/app.py": "A = 2\n" + "".join(f"X_{i} = {i + 1}\n" for i in range(10))}, "R1")
    r2_head = _commit_files(repo, {"pkg/app.py": "A = 3\n" + "".join(f"X_{i} = {i + 1}\n" for i in range(10))}, "R2")
    approved_comment = (
        "### Cross-family review\n"
        f"head: {r1_head}\n"
        "Reviewer family: google\n"
        "VERDICT: APPROVED\n"
        "Reviewer model: gemini-4-neon-high\n"
        "Reviewer effort: high\n"
        "Review score: absent\n"
        "Authored by: gpt-6.2-sol\n"
        "Task id: r1-check\n\n"
        "Withheld findings: 0\n"
        "Findings are held privately.\n\n"
        f"<!-- cf-verdict v1 sha={r1_head} task=r1-check started=2026-12-27T00:00:00.000000+00:00 "
        "verdict=APPROVED model=gemini-4-neon-high family=google effort=high -->"
    )
    pkt = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=approved_comment)
    assert pkt["prev_complete"] is True
    assert pkt["mode"] == "delta"
    assert pkt["open_findings"] == []


def test_protection_boundary_change_forces_full_diff_fallback(tmp_path: Path) -> None:
    """Defect class: cutting a repeat diff when a repair alters a protection boundary, guard, or permission check."""
    sec_file = "lu_machinery/review/example_gate.py"
    base_code = (
        "def evaluate(user: str, allowed: set[str]) -> str:\n"
        "    # note\n"
        "    if user not in allowed:\n"
        "        return 'deny'\n"
        "    return 'ok'\n"
        + "".join(f"CONST_{i} = {i}\n" for i in range(15))
    )
    repo, base_sha = _init_repo(tmp_path, {sec_file: base_code, ".github/workflows/ci.yml": "name: CI\n"})
    _git(repo, "checkout", "-q", "-b", "feature/sec")
    r1_code = base_code.replace("CONST_0 = 0", "CONST_0 = 10").replace("CONST_1 = 1", "CONST_1 = 11")
    r1_head = _commit_files(repo, {sec_file: r1_code, ".github/workflows/ci.yml": "name: CI v2\n"}, "R1")

    # 1) Comment-only edit on security_paths.py does NOT alter a protection boundary.
    r2_comment = _commit_files(repo, {sec_file: r1_code.replace("# note", "# clarified note")}, "R2 comment")
    reply = _findings_reply([_sample_finding("F1", path=sec_file, start_line=3)])
    pkt_comment = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_comment, prev_reply=reply)
    assert FALLBACK_PROTECTION_BOUNDARY not in pkt_comment["fallback_reasons"]

    # 2) Dropping a trust check without standalone keyword (TRUSTED_ASSOCIATIONS) must fail closed (F1).
    verdict_file = "lu_machinery/review/record_cf_verdict.py"
    r1_verdict = (
        "TRUSTED_ASSOCIATIONS = {'OWNER', 'MEMBER'}\n"
        "def _trusted_markers(comments, login):\n"
        "    out = []\n"
        "    for item in comments:\n"
        "        if item.get('author_association') not in TRUSTED_ASSOCIATIONS:\n"
        "            continue\n"
        "        out.append(item)\n"
        "    return out\n"
        + "".join(f"PAD_{i} = {i}\n" for i in range(15))
    )
    r1_with_verdict = _commit_files(repo, {verdict_file: r1_verdict}, "R1 add verdict gate")
    r2_dropped_trust = _commit_files(
        repo,
        {
            verdict_file: r1_verdict.replace(
                "        if item.get('author_association') not in TRUSTED_ASSOCIATIONS:\n            continue\n",
                "",
            )
        },
        "R2 drop TRUSTED_ASSOCIATIONS check",
    )
    pkt_guard = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_with_verdict,
        head=r2_dropped_trust,
        prev_reply=_findings_reply([_sample_finding("F1", path=verdict_file, start_line=5)]),
    )
    assert pkt_guard["mode"] == "full"
    assert FALLBACK_PROTECTION_BOUNDARY in pkt_guard["fallback_reasons"]
    assert any(verdict_file in item for item in pkt_guard["protection_boundary_evidence"])

    # 3) Code edit to a pure protection-boundary path (.github/workflows/ci.yml) triggers fallback.
    r2_wf = _commit_files(repo, {".github/workflows/ci.yml": "name: CI v3\n"}, "R2 workflow edit")
    pkt_wf = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_wf, prev_reply=reply)
    assert pkt_wf["mode"] == "full"
    assert FALLBACK_PROTECTION_BOUNDARY in pkt_wf["fallback_reasons"]

    # 4) Explicit flag forces protection_boundary_changed even on comment-only diff.
    pkt_explicit = build_repeat_review_packet(
        repo, base=base_sha, prev_head=r1_head, head=r2_comment, prev_reply=reply, protection_boundary_changed=True
    )
    assert pkt_explicit["mode"] == "full"
    assert FALLBACK_PROTECTION_BOUNDARY in pkt_explicit["fallback_reasons"]

    # 5) Shell `*)` deny arm edit, Python `*args` unpacking line edit, and mode+comment edit all fail closed (R2 F1).
    sh_file = "lu_machinery/lib/driver_scope.sh"
    sh_r1 = (
        "#!/bin/sh\n"
        "# scope check\n"
        "check_scope() {\n"
        "  case \"$1\" in\n"
        "    main) return 0 ;;\n"
        "    *) return 1 ;;\n"
        "  esac\n"
        "}\n"
        + "".join(f"# pad {i}\n" for i in range(15))
    )
    py_star_r1 = (
        "def run_cmd(flags):\n"
        "    return [\n"
        "        'git',\n"
        "        *flags,\n"
        "    ]\n"
        + "".join(f"S_{i} = {i}\n" for i in range(15))
    )
    r1_sh = _commit_files(repo, {sh_file: sh_r1, sec_file: py_star_r1}, "R1 shell deny arm and python star arg")
    sh_reply = _findings_reply([_sample_finding("F1", path=sh_file, start_line=6)])

    # 5a) Shell `*) return 1 ;;` flipped to `*) return 0 ;;` must NOT be skipped as a `*` comment.
    r2_sh_arm = _commit_files(repo, {sh_file: sh_r1.replace("*) return 1 ;;", "*) return 0 ;;")}, "R2 flip shell deny arm")
    pkt_sh_arm = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_sh, head=r2_sh_arm, prev_reply=sh_reply)
    assert pkt_sh_arm["mode"] == "full"
    assert FALLBACK_PROTECTION_BOUNDARY in pkt_sh_arm["fallback_reasons"]
    assert any(sh_file in item for item in pkt_sh_arm["protection_boundary_evidence"])

    # 5b) Python `*flags,` line removal must NOT be skipped as a `*` comment.
    _git(repo, "checkout", "-q", "-B", "feature/sec-star", r1_sh)
    r2_py_star = _commit_files(repo, {sec_file: py_star_r1.replace("        *flags,\n", "")}, "R2 drop star arg")
    pkt_py_star = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_sh, head=r2_py_star, prev_reply=sh_reply)
    assert pkt_py_star["mode"] == "full"
    assert FALLBACK_PROTECTION_BOUNDARY in pkt_py_star["fallback_reasons"]

    # 5c) File mode change (chmod +x) combined with a comment-only edit must still trigger protection_boundary_changed.
    _git(repo, "checkout", "-q", "-B", "feature/sec-mode", r1_sh)
    (repo / sh_file).write_text(sh_r1.replace("# scope check", "# clarified scope check"), encoding="utf-8")
    (repo / sh_file).chmod(0o755)
    _git(repo, "add", sh_file)
    _git(repo, "commit", "-q", "-m", "R2 chmod plus comment")
    r2_sh_mode = _git(repo, "rev-parse", "HEAD")
    pkt_sh_mode = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_sh, head=r2_sh_mode, prev_reply=sh_reply)
    assert pkt_sh_mode["mode"] == "full"
    assert FALLBACK_PROTECTION_BOUNDARY in pkt_sh_mode["fallback_reasons"]
    assert any(f"{sh_file}:mode(" in item for item in pkt_sh_mode["protection_boundary_evidence"])


def test_untouched_contested_finding_includes_full_finding_and_shifted_enclosing_function(tmp_path: Path) -> None:
    """Defect class: losing untouched/rebutted findings or mis-locating them after earlier lines shift."""
    r1_code = (
        "def alpha():\n"
        "    return 1\n\n"
        "def beta(x):\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return x * 2\n"
    )
    # R2 inserts 6 lines into alpha (shifting beta down by 6) while leaving beta untouched!
    r2_code = (
        "def alpha():\n"
        "    a = 1\n"
        "    b = 2\n"
        "    c = 3\n"
        "    d = 4\n"
        "    e = 5\n"
        "    return a + b + c + d + e\n\n"
        "def beta(x):\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return x * 2\n"
    )
    repo, base_sha = _init_repo(tmp_path, {"pkg/mod.py": "def alpha():\n    return 0\n"})
    _git(repo, "checkout", "-q", "-b", "feature/shift")
    r1_head = _commit_files(repo, {"pkg/mod.py": r1_code + "".join(f"K_{i} = {i}\n" for i in range(20))}, "R1")
    r2_head = _commit_files(repo, {"pkg/mod.py": r2_code + "".join(f"K_{i} = {i}\n" for i in range(20))}, "R2")

    f1 = _sample_finding("F1", priority="P1", path="pkg/mod.py", start_line=2, title="alpha wrong")
    f2 = _sample_finding(
        "F2", priority="P2", path="pkg/mod.py", start_line=5, title="beta negative guard", verbatim="    if x < 0:"
    )
    f3 = _sample_finding(
        "F3", priority="P3", path="pkg/mod.py", start_line=7, title="beta multiply", verbatim="    return x * 2"
    )
    packet = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_head,
        prev_reply=_findings_reply([f1, f2, f3]),
        dispositions={
            "F1": {"label": "fixed", "evidence": "updated alpha"},
            "F2": {"label": "no_live_trigger", "evidence": "callers validate x >= 0"},
            "F3": {"label": "contested", "evidence": "intentional 2x scaling"},
        },
    )

    assert packet["mode"] == "delta"
    assert [f["id"] for f in packet["open_findings"]] == ["F1", "F2", "F3"]
    # F2 and F3 sit in the same shifted function beta and must deduplicate into one enclosing section.
    beta_sections = [s for s in packet["enclosing_sections"] if s["symbol"] == "beta"]
    assert len(beta_sections) == 1
    assert beta_sections[0]["finding_ids"] == ["F2", "F3"]
    assert "return x * 2" in beta_sections[0]["code"]
    assert "no_live_trigger" in packet["brief_section"]
    assert "callers validate x >= 0" in packet["brief_section"]

    # F7: an author's undocumented `already_resolved` label must never silently drop a P0-P2 finding.
    packet_already = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_head,
        prev_reply=_findings_reply([f1, f2]),
        dispositions={"F1": {"label": "already_resolved", "evidence": "author claim"}},
    )
    assert [f["id"] for f in packet_already["open_findings"]] == ["F1", "F2"]
    assert packet_already["open_findings"][0]["author_disposition"]["label"] == "already_resolved"


def test_monolith_function_windowing_and_read_only_brief_wording(tmp_path: Path) -> None:
    """Defect class: monolith enclosing functions bloating repeat packets and write-verb lines failing read-only admission."""
    from argparse import Namespace

    from lu_machinery.dispatcher import brief_gate

    mono_lines = ["def giant_loop():\n", "    header_marker = 'SETUP'\n"]
    mono_lines.extend(f"    step_{i} = {i}\n" for i in range(400))
    mono_lines.append("    return step_399\n")
    repo, base_sha = _init_repo(tmp_path, {"pkg/giant.py": "def giant_loop():\n    return 0\n"})
    _git(repo, "checkout", "-q", "-b", "feature/mono")
    r1_head = _commit_files(repo, {"pkg/giant.py": "".join(mono_lines)}, "R1 giant")
    mono_lines[250] = "    step_248 = 999\n"
    r2_head = _commit_files(repo, {"pkg/giant.py": "".join(mono_lines)}, "R2 small fix")

    f1 = _sample_finding("F1", path="pkg/giant.py", start_line=251, verbatim="    step_248 = 248")
    pkt = build_repeat_review_packet(
        repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=_findings_reply([f1])
    )

    assert pkt["mode"] == "delta"
    sec = pkt["enclosing_sections"][0]
    assert sec["windowed"] is True
    assert "header_marker = 'SETUP'" in sec["code"]
    assert "step_248 = 999" in sec["code"]
    assert "lines omitted" in sec["code"]
    # Rendered brief section must pass the dispatcher's real read-only brief gate with zero refusals.
    args = Namespace(mode="read-only", owned_path=[], task_card=None, review_profile="infra", risk="high")
    inspected = brief_gate.inspect(args, pkt["brief_section"], "claude", tmp_path / "task.json")
    assert inspected.refusals == []


def test_closeout_cli_repeat_packet_json_and_brief_only_and_missing_files(tmp_path: Path) -> None:
    """Defect class: CLI argument/output breakage, mutating state file, or failing open on unreadable inputs."""
    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "def fn():\n    return 0\n"})
    _git(repo, "checkout", "-q", "-b", "feature/cli")
    r1_head = _commit_files(
        repo, {"pkg/app.py": "def fn():\n" + "".join(f"    x_{i} = {i}\n" for i in range(15)) + "    return 1\n"}, "R1"
    )
    r2_head = _commit_files(
        repo, {"pkg/app.py": "def fn():\n" + "".join(f"    x_{i} = {i}\n" for i in range(15)) + "    return 2\n"}, "R2"
    )
    reply_file = tmp_path / "r1.json"
    reply_file.write_text(_findings_reply([_sample_finding("F1", path="pkg/app.py", start_line=17)]), encoding="utf-8")
    disp_file = tmp_path / "disp.json"
    disp_file.write_text(json.dumps({"F1": {"label": "fixed", "evidence": "returned 2"}}), encoding="utf-8")
    state_file = tmp_path / "unused-state.json"

    def _invoke(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = closeout_cli.main(["--state-file", str(state_file), *argv])
        return rc, out.getvalue(), err.getvalue()

    rc, stdout, stderr = _invoke(
        "repeat-packet",
        "--base", base_sha,
        "--prev-head", r1_head,
        "--head", r2_head,
        "--prev-reply-file", str(reply_file),
        "--dispositions-file", str(disp_file),
        "--repo-root", str(repo),
    )
    assert rc == 0, stderr
    parsed = json.loads(stdout)
    assert parsed["mode"] == "delta"
    assert not state_file.exists()

    rc_md, stdout_md, stderr_md = _invoke(
        "repeat-packet",
        "--base", base_sha,
        "--prev-head", r1_head,
        "--head", r2_head,
        "--prev-reply-file", str(reply_file),
        "--repo-root", str(repo),
        "--brief-only",
    )
    assert rc_md == 0, stderr_md
    assert stdout_md.startswith("## Repeat-review packet")

    # Missing prev-reply-file fails closed with exit 1.
    rc_bad, _, err_bad = _invoke(
        "repeat-packet",
        "--base", base_sha,
        "--prev-head", r1_head,
        "--head", r2_head,
        "--prev-reply-file", str(tmp_path / "does-not-exist.json"),
        "--repo-root", str(repo),
    )
    assert rc_bad == 1
    assert "prev-reply-file unreadable" in err_bad


def test_pr_prev_reply_merges_two_seat_comments_and_fails_closed_on_unparseable_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: --pr keeping only the latest verdict comment at a head and dropping another seat's findings (F2)."""
    from lu_machinery.review import record_cf_verdict as recorder

    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "A = 1\n" + "".join(f"X_{i} = {i}\n" for i in range(15))})
    _git(repo, "checkout", "-q", "-b", "feature/two-seat")
    r1_head = _commit_files(repo, {"pkg/app.py": "A = 2\n" + "".join(f"X_{i} = {i + 1}\n" for i in range(15))}, "R1")
    r2_head = _commit_files(repo, {"pkg/app.py": "A = 3\n" + "".join(f"X_{i} = {i + 1}\n" for i in range(15))}, "R2")

    seat1_finding = _sample_finding("F1", priority="P1", path="pkg/app.py", start_line=1, title="Seat 1 blocking fault")
    seat1_comment = (
        f"### Cross-family review\nhead: {r1_head}\nReviewer family: anthropic\nVERDICT: CHANGES_REQUESTED\n"
        "Reviewer model: claude-opus-5-6\nReviewer effort: high\nReview score: absent\nAuthored by: gemini-4-neon-high\n"
        "Task id: r1-s1\n\n"
        f"<details><summary>Reviewer's reply</summary>\n\n{_findings_reply([seat1_finding])}\n\n</details>\n\n"
        f"<!-- cf-verdict v1 sha={r1_head} task=r1-s1 started=2026-12-27T00:00:00.000000+00:00 "
        "verdict=CHANGES_REQUESTED model=claude-opus-5-6 family=anthropic effort=high -->"
    )
    seat2_comment = (
        f"### Cross-family review\nhead: {r1_head}\nReviewer family: openai\nVERDICT: APPROVED\n"
        "Reviewer model: gpt-6.2-sol\nReviewer effort: high\nReview score: absent\nAuthored by: gemini-4-neon-high\n"
        "Task id: r1-s2\n\n"
        "Withheld findings: 0\nFindings are held privately.\n\n"
        f"<!-- cf-verdict v1 sha={r1_head} task=r1-s2 started=2026-12-27T00:01:00.000000+00:00 "
        "verdict=APPROVED model=gpt-6.2-sol family=openai effort=high -->"
    )
    fake_comments = [
        {
            "user": {"login": "bot"},
            "author_association": "OWNER",
            "created_at": "2026-12-27T00:00:00Z",
            "updated_at": "2026-12-27T00:00:00Z",
            "body": seat1_comment,
        },
        {
            "user": {"login": "bot"},
            "author_association": "OWNER",
            "created_at": "2026-12-27T00:01:00Z",
            "updated_at": "2026-12-27T00:01:00Z",
            "body": seat2_comment,
        },
    ]

    class _FakeAdapter:
        def __init__(self, _root: Path) -> None:
            pass

        def identity(self) -> str:
            return "bot"

        def comments(self, _slug: str, _pr: int) -> list[dict[str, Any]]:
            return fake_comments

    monkeypatch.setattr(recorder, "GitHubAdapter", _FakeAdapter)
    replies = closeout_cli._read_pr_prev_reply(repo, "agentic-machinery/machinery", 3920, r1_head)
    assert replies is not None and len(replies) == 2

    pkt = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=replies)
    assert pkt["mode"] == "delta"
    assert [f["id"] for f in pkt["open_findings"]] == ["F1"]
    assert "Seat 1 blocking fault" in pkt["brief_section"]

    # If the rejecting seat's comment has unparseable reply JSON while seat 2 approved, must fail closed to mode=full.
    unparseable_reject = (
        f"### Cross-family review\nhead: {r1_head}\nReviewer family: anthropic\nVERDICT: CHANGES_REQUESTED\n"
        "Reviewer model: claude-opus-5-6\nReviewer effort: high\nReview score: absent\nAuthored by: gemini-4-neon-high\n"
        "Task id: r1-s1\n\n"
        "<details><summary>Reviewer's reply</summary>\n\nNot valid JSON\n\n</details>\n\n"
        f"<!-- cf-verdict v1 sha={r1_head} task=r1-s1 started=2026-12-27T00:00:00.000000+00:00 "
        "verdict=CHANGES_REQUESTED model=claude-opus-5-6 family=anthropic effort=high -->"
    )
    fake_comments[0] = {**fake_comments[0], "body": unparseable_reject}
    replies_bad = closeout_cli._read_pr_prev_reply(repo, "agentic-machinery/machinery", 3920, r1_head)
    assert replies_bad is not None and len(replies_bad) == 2
    pkt_bad = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=replies_bad)
    assert pkt_bad["mode"] == "full"
    assert FALLBACK_INCOMPLETE_PREVIOUS in pkt_bad["fallback_reasons"]

    # If a trusted verdict marker itself is malformed, _read_pr_prev_reply also fails closed instead of skipping it.
    fake_comments[0] = {**fake_comments[0], "body": "<!-- cf-verdict v1 broken -->"}
    assert closeout_cli._read_pr_prev_reply(repo, "agentic-machinery/machinery", 3920, r1_head) is None


def test_private_helper_cross_module_callers_are_surfaced(tmp_path: Path) -> None:
    """Defect class: omitting cross-module callers of underscore-prefixed helpers (F3)."""
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "pkg/verdict.py": (
                "def _inherited_security_reviews(items):\n"
                "    return list(items)\n\n"
                "def _get(mapping, key):\n"
                "    return mapping.get(key)\n"
                + "".join(f"V_{i} = {i}\n" for i in range(15))
            ),
            "pkg/release_cut.py": (
                "from pkg import verdict\n\n"
                "def cut_release(items):\n"
                "    return verdict._inherited_security_reviews(items)\n"
            ),
        },
    )
    _git(repo, "checkout", "-q", "-b", "feature/priv-caller")
    r1_verdict = (repo / "pkg/verdict.py").read_text(encoding="utf-8").replace("V_0 = 0", "V_0 = 10").replace("V_1 = 1", "V_1 = 11")
    r1_head = _commit_files(repo, {"pkg/verdict.py": r1_verdict}, "R1")
    r2_verdict = r1_verdict.replace("return list(items)", "return tuple(items)").replace("return mapping.get(key)", "return mapping.get(key, None)")
    r2_head = _commit_files(repo, {"pkg/verdict.py": r2_verdict}, "R2 edit private helpers")

    pkt = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_head,
        prev_reply=_findings_reply([_sample_finding("F1", path="pkg/verdict.py", start_line=2)]),
    )
    by_sym = {fn["symbol"]: fn for fn in pkt["changed_functions"]}
    assert any(c["path"] == "pkg/release_cut.py" for c in by_sym["_inherited_security_reviews"]["callers"])
    assert "pkg/release_cut.py:4" in pkt["brief_section"]
    # Generic private name `_get` stays package-scoped and states its scope explicitly instead of claiming repo-wide none.
    assert by_sym["_get"]["caller_search_scope"] == "pkg"
    assert "Callers (scoped to `pkg`): no direct call sites found at HEAD." in pkt["brief_section"]


def test_local_import_inside_function_surfaces_data_source(tmp_path: Path) -> None:
    """Defect class: missing data sources imported locally inside a changed function or helper (F4)."""
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/store.py": (
                "class SessionStreamStore:\n"
                "    def list_remote_projections(self):\n"
                "        return []\n\n"
                "def load_state(name: str) -> dict:\n"
                "    return {'name': name}\n"
            ),
            "pkg/router.py": (
                "def handle(name: str):\n"
                "    from pkg.store import SessionStreamStore, load_state\n"
                "    state = load_state(name)\n"
                "    rows = SessionStreamStore().list_remote_projections()\n"
                "    return state, rows\n"
                + "".join(f"R_{i} = {i}\n" for i in range(15))
            ),
        },
    )
    _git(repo, "checkout", "-q", "-b", "feature/local-import")
    r1_router = (repo / "pkg/router.py").read_text(encoding="utf-8").replace("R_0 = 0", "R_0 = 1").replace("R_1 = 1", "R_1 = 2")
    r1_head = _commit_files(repo, {"pkg/router.py": r1_router}, "R1")
    r2_router = r1_router.replace("return state, rows", "return state, list(rows)")
    r2_head = _commit_files(repo, {"pkg/router.py": r2_router}, "R2")

    pkt = build_repeat_review_packet(
        repo,
        base=base_sha,
        prev_head=r1_head,
        head=r2_head,
        prev_reply=_findings_reply([_sample_finding("F1", path="pkg/router.py", start_line=5)]),
    )
    srcs = {(s["path"], s["symbol"]) for s in pkt["changed_functions"][0]["data_sources"]}
    assert ("pkg/store.py", "load_state") in srcs
    assert ("pkg/store.py", "SessionStreamStore.list_remote_projections") in srcs
    assert "pkg/store.py" in pkt["brief_section"]


def test_joined_frozen_brief_and_packet_preserve_single_review_target_for_dispatcher(tmp_path: Path) -> None:
    """Defect class: packet repeating `Review target:` and breaking dispatcher/store.py review_base_sha recording (F5)."""
    import re

    from lu_machinery.common.commit_id import COMMIT_ID

    repo, base_sha = _init_repo(tmp_path, {"pkg/app.py": "def fn():\n    return 0\n"})
    _git(repo, "checkout", "-q", "-b", "feature/target-line")
    r1_head = _commit_files(repo, {"pkg/app.py": "def fn():\n" + "".join(f"    v_{i} = {i}\n" for i in range(15)) + "    return 1\n"}, "R1")
    r2_head = _commit_files(repo, {"pkg/app.py": "def fn():\n" + "".join(f"    v_{i} = {i}\n" for i in range(15)) + "    return 2\n"}, "R2")

    pkt = build_repeat_review_packet(
        repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=_findings_reply([_sample_finding("F1", path="pkg/app.py", start_line=17)])
    )
    joined_prompt = (
        f"# Round 2 review\n\nReview target: {pkt['merge_base']}..{r2_head}\n\n"
        f"{pkt['brief_section']}"
    ).encode()
    # Exact check from lu_machinery/dispatcher/store.py:260-262
    assert re.findall(rb"(?m)^Review target: (\S+)[ \t\r]*$", joined_prompt) == [f"{pkt['merge_base']}..{r2_head}".encode()]
    assert set(re.findall(rf"\b({COMMIT_ID.pattern})\.\.\.?".encode() + r2_head.encode(), joined_prompt)) == {
        pkt["merge_base"].encode()
    }


def test_plain_delta_packet_reduces_diff_volume_by_at_least_forty_percent(tmp_path: Path) -> None:
    """Defect class: repeat-review delta packet failing to reduce diff volume on a focused repair of a larger change."""
    base_files = {
        "pkg/core.py": "def run_step(x: int) -> int:\n    return x\n",
        "pkg/helper.py": "def aux(n: int) -> int:\n    return n\n",
    }
    repo, base_sha = _init_repo(tmp_path, base_files)
    _git(repo, "checkout", "-q", "-b", "feature/volume")
    r1_core = "def run_step(x: int) -> int:\n    total = x\n    return total\n"
    r1_helper = (
        "def aux(n: int) -> int:\n"
        + "".join(f"    accumulator_{j} = n + {j}  # untouched helper computation\n" for j in range(160))
        + "    return accumulator_0\n"
    )
    r1_head = _commit_files(repo, {"pkg/core.py": r1_core, "pkg/helper.py": r1_helper}, "R1")
    r2_head = _commit_files(repo, {"pkg/core.py": "def run_step(x: int) -> int:\n    total = x + 1\n    return total\n"}, "R2 fix")

    finding = _sample_finding("F1", path="pkg/core.py", start_line=2, verbatim="    total = x")
    pkt = build_repeat_review_packet(repo, base=base_sha, prev_head=r1_head, head=r2_head, prev_reply=_findings_reply([finding]))
    full_diff = _git(repo, "diff", "--no-renames", f"{pkt['merge_base']}..{r2_head}")
    assert pkt["mode"] == "delta"
    assert [f["id"] for f in pkt["open_findings"]] == ["F1"]
    reduction = 1.0 - (len(pkt["brief_section"].encode("utf-8")) / len(full_diff.encode("utf-8")))
    assert reduction >= 0.40, f"expected >= 40% reduction, got {reduction:.1%}"
