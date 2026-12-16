"""Schema validation, privacy refusals, F7-F9 contracts and append-only check tests (#2336)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.credits.check import check_repo
from lu_machinery.credits.schema import (
    ROW_SCHEMA,
    SUMMARY_SCHEMA,
    CreditsError,
    canonical_row_line,
    format_summary_json,
    reduce_page_summary,
    reduce_summary,
    sha256_bytes,
    validate_row,
)

SHA1_A = "a" * 40
SHA1_B = "b" * 40
SHA256_A = "1" * 64
SHA256_B = "2" * 64
SHA256_MANIFEST = "c" * 64


def _base_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "schema": ROW_SCHEMA,
        "surface": "daily-pack",
        "page": "pack-1",
        "role": "reviewer",
        "model": "gpt-6.2-sol",
        "family": "openai",
        "verdict": "APPROVED",
        "round": 1,
        "task": "turn-review-1",
        "pr": 10,
        "commit": SHA1_A,
        "date": "2026-12-08",
        "page_sha256": SHA256_A,
        "checked_head": SHA1_B,
        "checked_sha256": SHA256_A,
        "evidence": {
            "kind": "verdict",
            "repository": "kube-dojo/kube-dojo.github.io",
            "pr": 10,
            "head": SHA1_B,
            "task": "turn-review-1",
        },
    }
    row.update(overrides)
    return row


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=sanitized_git_env(),
        timeout=30,
    ).stdout.strip()


def _init_fixture_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a fixture Git repo with one page, two credits rows and a valid summary."""
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "user.name", "Fixture")

    surfaces = {
        "schema": "credits_surfaces.v1",
        "credits_dir": "credits",
        "summary_file": "credits/summary.json",
        "surfaces": [
            {
                "surface": "daily-pack",
                "page_pattern": r"^src/data/daily/(?P<page>[a-z0-9][a-z0-9._-]*)\.ts$",
                "exclude_pages": ["registry"],
                "record_dir": "credits/daily",
                "record_paths": [],
            }
        ],
    }
    (repo / "credits").mkdir(parents=True)
    (repo / "credits" / "surfaces.v1.json").write_text(json.dumps(surfaces, indent=2) + "\n", encoding="utf-8")

    page_bytes = b"export const pack = 1;\n"
    page_sha = sha256_bytes(page_bytes)
    page_file = repo / "src" / "data" / "daily" / "alpha.ts"
    page_file.parent.mkdir(parents=True)
    page_file.write_bytes(page_bytes)
    _git(repo, "add", ".")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add alpha (#1)")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    writer = _base_row(
        page="alpha",
        role="writer",
        model="gpt-6.2-sol",
        family="openai",
        verdict=None,
        round=0,
        pr=1,
        commit=commit_sha,
        page_sha256=page_sha,
        checked_head=None,
        checked_sha256=None,
        evidence={"kind": "git", "path": "src/data/daily/alpha.ts", "commit": commit_sha},
    )
    reviewer = _base_row(
        page="alpha",
        role="reviewer",
        model="claude-opus-5-5",
        family="anthropic",
        verdict="APPROVED",
        round=1,
        pr=1,
        commit=commit_sha,
        page_sha256=page_sha,
        checked_head=commit_sha,
        checked_sha256=page_sha,
        evidence={
            "kind": "verdict",
            "repository": "kube-dojo/kube-dojo.github.io",
            "pr": 1,
            "head": commit_sha,
            "task": "turn-review-1",
        },
    )
    row_file = repo / "credits" / "daily" / "alpha.jsonl"
    row_file.parent.mkdir(parents=True, exist_ok=True)
    row_file.write_text(
        canonical_row_line(writer) + "\n" + canonical_row_line(reviewer) + "\n",
        encoding="utf-8",
    )
    summary = reduce_summary({"daily-pack/alpha": [writer, reviewer]})
    (repo / "credits" / "summary.json").write_text(format_summary_json(summary), encoding="utf-8")
    _git(repo, "add", "credits")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "record credits")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, page_sha


def test_f7_checked_head_accepts_40_and_64_hex_and_refuses_other_lengths() -> None:
    """Defect class (F7): checked_head rejects valid 64-hex A1 manifest digests or accepts non-40/64-hex strings."""
    git_row = validate_row(_base_row(checked_head=SHA1_A))
    assert git_row["checked_head"] == SHA1_A

    manifest_row = validate_row(
        _base_row(
            surface="a1-lesson",
            page="who-am-i/1",
            role="verifier",
            verdict="APPROVE",
            checked_head=SHA256_MANIFEST,
            checked_sha256=SHA256_A,
            evidence={
                "kind": "store",
                "store": "findings_db",
                "key": "a1/rev-1/att-1",
                "sha256": SHA256_B,
            },
        )
    )
    assert manifest_row["checked_head"] == SHA256_MANIFEST

    for bad_head in ("a" * 39, "a" * 41, "a" * 63, "a" * 65, "A" * 40, "A" * 64, "not-a-digest"):
        with pytest.raises(CreditsError) as exc:
            validate_row(_base_row(checked_head=bad_head))
        assert exc.value.code == "invalid_checked_head"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(role="writer", verdict=None, round=0, checked_head=SHA1_A, checked_sha256=None))
    assert exc.value.code == "invalid_checked_head"


def test_f8_unknown_checked_bytes_use_checked_unknown_reason_distinct_from_model_reason() -> None:
    """Defect class (F8): unknown checked bytes conflict with unknown_reason (which is only for model: null)."""
    # Known model + unknown checked bytes uses checked_unknown_reason (no unknown_reason).
    archived_verifier = validate_row(
        _base_row(
            role="verifier",
            model="claude-opus-5-5",
            family="anthropic",
            verdict="APPROVED",
            checked_head=None,
            checked_sha256=None,
            checked_unknown_reason="not_recorded",
            evidence={"kind": "git", "path": "archive/meta.json", "commit": SHA1_A},
        )
    )
    assert "unknown_reason" not in archived_verifier
    assert archived_verifier["checked_unknown_reason"] == "not_recorded"

    # Both model and checked bytes unknown keep both reason fields independently.
    both_unknown = validate_row(
        _base_row(
            role="verifier",
            model=None,
            family="unknown",
            unknown_reason="model_not_in_catalog",
            verdict="APPROVED",
            checked_head=None,
            checked_sha256=None,
            checked_unknown_reason="not_recorded",
            evidence={"kind": "git", "path": "archive/meta.json", "commit": SHA1_A},
        )
    )
    assert both_unknown["unknown_reason"] == "model_not_in_catalog"
    assert both_unknown["checked_unknown_reason"] == "not_recorded"

    # Missing checked_unknown_reason when checked_sha256 is null must fail closed.
    with pytest.raises(CreditsError) as missing_exc:
        validate_row(_base_row(checked_sha256=None))
    assert missing_exc.value.code == "missing_checked_unknown_reason"

    # Using unknown_reason when model is non-null must still fail closed.
    with pytest.raises(CreditsError) as model_reason_exc:
        validate_row(_base_row(unknown_reason="not_recorded", checked_sha256=None, checked_unknown_reason="not_recorded"))
    assert model_reason_exc.value.code == "unexpected_unknown_reason"

    # Supplying checked_unknown_reason when checked_sha256 is known or on writer/reviser must fail closed.
    with pytest.raises(CreditsError) as extra_exc:
        validate_row(_base_row(checked_sha256=SHA256_A, checked_unknown_reason="not_recorded"))
    assert extra_exc.value.code == "unexpected_checked_unknown_reason"

    with pytest.raises(CreditsError) as writer_exc:
        validate_row(
            _base_row(
                role="writer",
                verdict=None,
                round=0,
                checked_head=None,
                checked_sha256=None,
                checked_unknown_reason="not_recorded",
            )
        )
    assert writer_exc.value.code == "unexpected_checked_unknown_reason"


def test_f9_summary_has_no_watermarks_and_check_recomputes_offline(tmp_path: Path) -> None:
    """Defect class (F9): host-local watermarks inside credits/summary.json prevent offline summary verification."""
    repo, base_sha, _ = _init_fixture_repo(tmp_path)
    summary_path = repo / "credits" / "summary.json"
    summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
    assert set(summary_data.keys()) == {"schema", "pages"}
    assert "watermarks" not in summary_data

    # Offline check succeeds with zero host state (no findings DB, no publications ledger).
    ok_result = check_repo(repo, base=base_sha, head=base_sha)
    assert ok_result.ok is True
    assert ok_result.pages_checked == 1
    assert ok_result.rows_checked == 2

    # Injecting watermarks into summary.json must be refused as summary_stale.
    summary_data["watermarks"] = {"findings_db/a1": 1, "verdict_ledger": 2}
    summary_path.write_text(json.dumps(summary_data, indent=2) + "\n", encoding="utf-8")
    stale_result = check_repo(repo)
    assert stale_result.ok is False
    assert any(err["code"] == "summary_stale" for err in stale_result.errors)


def test_forbidden_privacy_fields_and_non_catalog_models_refused_before_write() -> None:
    """Defect class: forbidden privacy fields, host paths, bad evidence or non-catalog models bypass row validation."""
    for forbidden in ("author_name", "login", "account", "pool", "effort", "harness", "host", "storage_path"):
        with pytest.raises(CreditsError) as exc:
            validate_row(_base_row(**{forbidden: "value"}))
        assert exc.value.code == "forbidden_field"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(model="not-in-catalog-99"))
    assert exc.value.code == "invalid_model"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(family="anthropic"))  # gpt-6.2-sol is openai
    assert exc.value.code == "invalid_family"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(evidence={"kind": "unknown_kind"}))
    assert exc.value.code == "invalid_evidence"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(evidence={"kind": "git", "path": "../outside.md", "commit": SHA1_A}))
    assert exc.value.code == "invalid_evidence"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(evidence={"kind": "store", "store": "other_db", "key": "x", "sha256": SHA256_A}))
    assert exc.value.code == "invalid_evidence"

    with pytest.raises(CreditsError) as exc:
        validate_row(_base_row(task="INVALID TASK ID"))
    assert exc.value.code == "invalid_task"


def test_check_refuses_rewritten_reordered_orphaned_and_stale_summary(tmp_path: Path) -> None:
    """Defect class: credits check fails to reject rewritten, reordered, orphaned rows or stale summaries."""
    repo, base_sha, page_sha = _init_fixture_repo(tmp_path)
    row_file = repo / "credits" / "daily" / "alpha.jsonl"
    summary_file = repo / "credits" / "summary.json"
    original_lines = row_file.read_text(encoding="utf-8").splitlines()

    # 1. Valid append passes check --base/--head.
    appended_row = _base_row(
        page="alpha",
        role="reviser",
        model="gemini-4-neon",
        family="google",
        verdict=None,
        round=0,
        pr=2,
        commit=SHA1_B,
        page_sha256=page_sha,
        checked_head=None,
        checked_sha256=None,
        evidence={"kind": "git", "path": "src/data/daily/alpha.ts", "commit": SHA1_B},
    )
    row_file.write_text("\n".join([*original_lines, canonical_row_line(appended_row)]) + "\n", encoding="utf-8")
    all_rows = [json.loads(line) for line in row_file.read_text(encoding="utf-8").splitlines()]
    summary_file.write_text(format_summary_json(reduce_summary({"daily-pack/alpha": all_rows})), encoding="utf-8")
    _git(repo, "add", "credits")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "append row")
    append_sha = _git(repo, "rev-parse", "HEAD")
    assert check_repo(repo, base=base_sha, head=append_sha).ok is True

    # 2. Reordered existing lines -> credits_reordered.
    _git(repo, "checkout", "-q", "-b", "case-reordered", base_sha)
    row_file.write_text("\n".join(reversed(original_lines)) + "\n", encoding="utf-8")
    _git(repo, "add", "credits")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "reorder rows")
    reordered_sha = _git(repo, "rev-parse", "HEAD")
    reordered = check_repo(repo, base=base_sha, head=reordered_sha)
    assert reordered.ok is False
    assert any(err["code"] == "credits_reordered" for err in reordered.errors)

    # 3. Rewritten existing line -> credits_rewritten.
    _git(repo, "checkout", "-q", "-b", "case-rewritten", base_sha)
    mutated = json.loads(original_lines[1])
    mutated["date"] = "2026-12-09"
    row_file.write_text(original_lines[0] + "\n" + canonical_row_line(mutated) + "\n", encoding="utf-8")
    _git(repo, "add", "credits")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "rewrite row")
    rewritten_sha = _git(repo, "rev-parse", "HEAD")
    rewritten = check_repo(repo, base=base_sha, head=rewritten_sha)
    assert rewritten.ok is False
    assert any(err["code"] == "credits_rewritten" for err in rewritten.errors)

    # 4. Orphaned row file (no matching page file) -> credits_orphaned.
    _git(repo, "checkout", "-q", "-b", "case-orphaned", base_sha)
    orphan = repo / "credits" / "daily" / "ghost.jsonl"
    orphan_row = _base_row(page="ghost", checked_head=SHA1_A, checked_sha256=SHA256_A)
    orphan.write_text(canonical_row_line(orphan_row) + "\n", encoding="utf-8")
    _git(repo, "add", "credits")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "orphan row")
    orphan_sha = _git(repo, "rev-parse", "HEAD")
    orphaned = check_repo(repo, base=base_sha, head=orphan_sha)
    assert orphaned.ok is False
    assert any(err["code"] == "credits_orphaned" for err in orphaned.errors)

    # 5. Stale summary -> summary_stale.
    _git(repo, "checkout", "-q", "-b", "case-stale", base_sha)
    summary_file.write_text(json.dumps({"schema": SUMMARY_SCHEMA, "pages": {}}) + "\n", encoding="utf-8")
    _git(repo, "add", "credits")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "stale summary")
    stale_sha = _git(repo, "rev-parse", "HEAD")
    stale = check_repo(repo, base=base_sha, head=stale_sha)
    assert stale.ok is False
    assert any(err["code"] == "summary_stale" for err in stale.errors)

    # 6. Deleting page + credits file together is permitted; deleting credits file alone is refused.
    _git(repo, "checkout", "-q", "-b", "case-delete-only-credits", base_sha)
    row_file.unlink()
    summary_file.write_text(format_summary_json(reduce_summary({})), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "delete credits only")
    del_only_sha = _git(repo, "rev-parse", "HEAD")
    assert any(err["code"] == "credits_rewritten" for err in check_repo(repo, base=base_sha, head=del_only_sha).errors)

    _git(repo, "checkout", "-q", "-b", "case-delete-both", base_sha)
    (repo / "src" / "data" / "daily" / "alpha.ts").unlink()
    row_file.unlink()
    summary_file.write_text(format_summary_json(reduce_summary({})), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "delete page and credits")
    del_both_sha = _git(repo, "rev-parse", "HEAD")
    assert check_repo(repo, base=base_sha, head=del_both_sha).ok is True


def test_summary_checkers_only_count_current_page_sha256() -> None:
    """Defect class: summary reduction credits stale-byte or non-approving checks as current-version checkers."""
    rows = [
        _base_row(role="writer", model="gpt-6.2-sol", family="openai", verdict=None, round=0, page_sha256=SHA256_A, checked_head=None, checked_sha256=None),
        # Approved an earlier version -> must NOT appear in checkers.
        _base_row(role="reviewer", model="claude-opus-5-5", family="anthropic", verdict="APPROVED", round=1, page_sha256=SHA256_A, checked_sha256=SHA256_A),
        # Revised bytes to SHA256_B.
        _base_row(role="reviser", model="claude-opus-5-5", family="anthropic", verdict=None, round=0, page_sha256=SHA256_B, checked_head=None, checked_sha256=None),
        # Requested changes on current bytes -> must NOT appear in checkers.
        _base_row(role="reviewer", model="gemini-4-neon", family="google", verdict="CHANGES_REQUESTED", round=1, page_sha256=SHA256_B, checked_sha256=SHA256_B),
        # Unknown checked bytes -> must NOT appear in checkers.
        _base_row(role="verifier", model="gemini-4-neon", family="google", verdict="APPROVED", round=1, page_sha256=SHA256_B, checked_head=None, checked_sha256=None, checked_unknown_reason="not_recorded"),
        # Approved current bytes -> MUST be the sole checker.
        _base_row(role="reviewer", model="gpt-6.2-sol", family="openai", verdict="APPROVED", round=2, page_sha256=SHA256_B, checked_sha256=SHA256_B),
    ]
    reduced = reduce_page_summary(rows)
    assert reduced == {
        "writer": "gpt-6.2-sol",
        "revisers": ["claude-opus-5-5"],
        "checkers": ["gpt-6.2-sol"],
        "incomplete": False,
        "page_sha256": SHA256_B,
    }
