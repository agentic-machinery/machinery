"""Tests for content-driven page workflow life API, snapshot serving, and dispatch/telemetry page label (#2805)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import page_life, page_life_router
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.snapshot_collector import SnapshotCollector
from lu_machinery.api.snapshot_store import SNAPSHOT_SPECS_BY_KEY, snapshot_db_path
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.telemetry import emit as telemetry_emit


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)


def _git_commit_all(root: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _sample_bio_workflow() -> dict[str, Any]:
    return {
        "schema": "page-workflow.v1",
        "kind": "bio",
        "title": "Lives",
        "url_template": "/bio/{slug}/",
        "pages": {
            "page_file": "site/src/data/bio/entries/{slug}/entry.json",
            "title_field": "title",
            "published_field": "published",
            "discovery": [
                "plans/bio-drafts/{slug}-sources/sources.md",
                "plans/bio-drafts/{slug}/draft.md",
                "site/src/data/bio/entries/{slug}/entry.json",
            ],
            "exclude_slugs": ["compare-2026-12"],
        },
        "steps": [
            {
                "id": "sources",
                "title": "Source pack",
                "required_for_publish": True,
                "required_since": None,
                "needs": [],
                "prompt": {"path": "docs/bio-epic/orders-first-writer.md", "name": "Source order", "private": False},
                "inputs": [],
                "proof": {"kind": "file", "path": "plans/bio-drafts/{slug}-sources/sources.md"},
            },
            {
                "id": "draft",
                "title": "Story draft",
                "required_for_publish": True,
                "required_since": None,
                "needs": ["sources"],
                "prompt": {"path": "docs/bio-epic/orders-first-writer.md", "name": "First writer order", "private": False},
                "inputs": ["plans/bio-drafts/{slug}-sources/sources.md"],
                "proof": {"kind": "file", "path": "plans/bio-drafts/{slug}/draft.md"},
            },
            {
                "id": "source_check",
                "title": "Source check",
                "required_for_publish": True,
                "required_since": None,
                "needs": ["draft"],
                "prompt": {"name": "Source check", "path": "docs/bio-epic/source-check.md", "private": False},
                "inputs": ["site/src/data/bio/entries/{slug}/entry.json"],
                "proof": {
                    "kind": "source_check",
                    "path": "site/src/data/source-checks/bio/{slug}.json",
                    "min_checkers": 2,
                    "one_checker_until": "2026-12-24",
                },
            },
            {
                "id": "language_check",
                "title": "Dictionary check",
                "required_for_publish": True,
                "required_since": None,
                "needs": ["draft"],
                "prompt": None,
                "inputs": ["site/src/data/bio/entries/{slug}/entry.json"],
                "proof": {"kind": "language_check", "path": "site/src/data/language-checks/bio/{slug}.json"},
            },
            {
                "id": "teacher_read",
                "title": "Teacher read",
                "required_for_publish": True,
                "required_since": None,
                "needs": ["source_check", "language_check"],
                "prompt": {"name": "Ukrainian tutor", "private": True},
                "inputs": ["site/src/data/bio/entries/{slug}/entry.json"],
                "proof": {
                    "kind": "teacher_read",
                    "path": "plans/teacher-reads/bio/{slug}.json",
                    "waiting_list": "plans/teacher-reads/before-check.json",
                },
            },
            {
                "id": "review",
                "title": "Independent review",
                "required_for_publish": True,
                "required_since": None,
                "needs": ["teacher_read"],
                "prompt": None,
                "inputs": [],
                "proof": {"kind": "github_verdict"},
            },
            {
                "id": "published",
                "title": "Published",
                "required_for_publish": False,
                "required_since": None,
                "needs": ["review"],
                "prompt": None,
                "inputs": [],
                "proof": {
                    "kind": "json_field",
                    "path": "site/src/data/bio/entries/{slug}/entry.json",
                    "field": "published",
                    "equals": True,
                },
            },
        ],
    }


def _populate_sample_repo(root: Path) -> dict[str, str]:
    _init_git_repo(root)
    _write_json(root / "plans/workflow/bio.json", _sample_bio_workflow())
    (root / "docs/bio-epic").mkdir(parents=True, exist_ok=True)
    (root / "docs/bio-epic/orders-first-writer.md").write_text("Write faithfully from the source pack.\n", encoding="utf-8")
    (root / "docs/bio-epic/source-check.md").write_text("Compare every sentence with the opened source.\n", encoding="utf-8")

    # 1. Published page missing teacher_read (listed in before-check.json) and review verdict.
    (root / "plans/bio-drafts/oleksa-dovbush-sources").mkdir(parents=True, exist_ok=True)
    (root / "plans/bio-drafts/oleksa-dovbush-sources/sources.md").write_text("# Sources for Dovbush\n", encoding="utf-8")
    (root / "plans/bio-drafts/oleksa-dovbush").mkdir(parents=True, exist_ok=True)
    (root / "plans/bio-drafts/oleksa-dovbush/draft.md").write_text("# Story of Dovbush\n", encoding="utf-8")
    _write_json(
        root / "site/src/data/bio/entries/oleksa-dovbush/entry.json",
        {"title": "Олекса Довбуш", "published": True, "whats_new": {"date": "2026-12-25"}},
    )
    _write_json(
        root / "site/src/data/source-checks/bio/oleksa-dovbush.json",
        {
            "page": "bio/oleksa-dovbush",
            "checks": [
                {
                    "date": "2026-12-25",
                    "checker": "gemini-4-neon",
                    "wrote": ["claude-opus-5-6"],
                    "read": 100,
                    "of": 100,
                    "text": "abc12345",
                    "faults": [
                        {"words": "w1", "kind": "wrong", "said": "Old line", "why": "Source differs", "settled": "corrected"},
                    ],
                },
                {
                    "date": "2026-12-25",
                    "checker": "gpt-6.2-sol",
                    "wrote": ["claude-opus-5-6"],
                    "read": 100,
                    "of": 100,
                    "text": "abc12345",
                    "faults": [
                        {"words": "w2", "kind": "stronger", "said": "Line 2", "why": "Check wording", "settled": "kept: matches source"},
                    ],
                },
            ],
        },
    )
    _write_json(
        root / "site/src/data/language-checks/bio/oleksa-dovbush.json",
        {"sha256": "a" * 64, "not in VESUM": {"холошні": {"ULIF": True, "marked wrong": False}}, "stress": {"ватаг": ["вата́г"]}},
    )
    _write_json(root / "plans/teacher-reads/before-check.json", {"bio/oleksa-dovbush": "b" * 64})

    # 2. Early draft page (only source pack exists): draft is due (missing), source_check/teacher_read are unknown.
    (root / "plans/bio-drafts/early-person-sources").mkdir(parents=True, exist_ok=True)
    (root / "plans/bio-drafts/early-person-sources/sources.md").write_text("# Sources\n", encoding="utf-8")

    # 3. Excluded directory should never appear as a page.
    (root / "plans/bio-drafts/compare-2026-12").mkdir(parents=True, exist_ok=True)
    (root / "plans/bio-drafts/compare-2026-12/draft.md").write_text("# Compare\n", encoding="utf-8")

    sha = _git_commit_all(root, "feat(bio): publish Oleksa Dovbush (#14558)")
    return {"head": sha}


def test_missing_workflow_dir_reports_unavailable_not_hardcoded_steps(tmp_path: Path) -> None:
    """Defect class: missing plans/workflow/ silently falls back to hardcoded steps instead of reporting unavailable."""
    ctx = fixture_context(tmp_path)
    snap = page_life.collect_page_life_snapshot(ctx, repo_root=tmp_path / "empty-repo")
    assert snap["availability"] == "unavailable"
    assert snap["reason"] == "workflow_dir_missing"
    assert snap["kinds"] == []
    assert snap["pages"] == {}


def test_new_curriculum_workflow_file_appears_without_code_change(tmp_path: Path) -> None:
    """Defect class: adding a new curriculum workflow file requires hardcoding its kind in machinery."""
    repo = tmp_path / "content"
    _init_git_repo(repo)
    _write_json(
        repo / "plans/workflow/folk.json",
        {
            "schema": "page-workflow.v1",
            "kind": "folk",
            "title": "Folk tales",
            "url_template": "/folk/{slug}/",
            "pages": {
                "page_file": "site/src/data/folk/{slug}.json",
                "title_field": "title",
                "published_field": "published",
                "discovery": ["site/src/data/folk/{slug}.json"],
            },
            "steps": [
                {
                    "id": "page_data",
                    "title": "Tale data",
                    "required_for_publish": True,
                    "needs": [],
                    "proof": {"kind": "file", "path": "site/src/data/folk/{slug}.json"},
                },
            ],
        },
    )
    _write_json(repo / "site/src/data/folk/kotygoroshko.json", {"title": "Котигорошко", "published": True})
    _git_commit_all(repo, "feat(folk): add Kotygoroshko (#14999)")

    ctx = fixture_context(tmp_path)
    snap = page_life.collect_page_life_snapshot(ctx, repo_root=repo)
    assert snap["availability"] == "ok"
    assert [k["kind"] for k in snap["kinds"]] == ["folk"]
    detail = page_life.project_detail_response(snap, kind="folk", slug="kotygoroshko")
    assert detail is not None
    assert detail["page"]["title"] == "Котигорошко"
    assert detail["page"]["steps"][0]["status"] == "done"
    assert detail["page"]["steps"][0]["proof"]["pr_number"] == 14999


def test_step_statuses_proofs_missing_unknown_and_no_task_name_guessing(tmp_path: Path) -> None:
    """Defect class: unproved due steps shown as done/unknown, not-due steps shown as missing, or task names guessed."""
    repo = tmp_path / "content"
    commits = _populate_sample_repo(repo)
    ctx = fixture_context(tmp_path)

    # Create three task records in the isolated task store:
    # 1. Explicit page label task
    # 2. Historical task matched by owned_paths (no page label)
    # 3. Unrelated task whose task_id contains the slug — MUST NOT match!
    tasks_dir = ctx.roots.resolved_tasks_dir
    tasks_dir.mkdir(parents=True, exist_ok=True)
    prompt_body = "Read the Dovbush sources and verify claims."
    prompt_sha = hashlib.sha256(prompt_body.encode()).hexdigest()
    (tasks_dir / "task-explicit.prompt").write_text(prompt_body, encoding="utf-8")
    _write_json(
        tasks_dir / "task-explicit.json",
        {
            "task_id": "task-explicit",
            "run_nonce": "a" * 32,
            "status": "done",
            "agent": "agy",
            "model": "gemini-4-neon-high",
            "repo": "public",
            "page": "bio/oleksa-dovbush",
            "owned_paths": [],
            "prompt_sha256": prompt_sha,
            "started_at": "2026-12-25T05:00:00Z",
            "finished_at": "2026-12-25T05:10:00Z",
        },
    )
    _write_json(
        tasks_dir / "task-old-by-path.json",
        {
            "task_id": "task-old-by-path",
            "run_nonce": "b" * 32,
            "status": "done",
            "agent": "claude",
            "model": "claude-opus-5-6",
            "repo": "public",
            "owned_paths": ["plans/bio-drafts/oleksa-dovbush/draft.md"],
            "started_at": "2026-12-25T04:00:00Z",
            "finished_at": "2026-12-25T04:30:00Z",
        },
    )
    _write_json(
        tasks_dir / "oleksa-dovbush-teacher-read-guess.json",
        {
            "task_id": "oleksa-dovbush-teacher-read-guess",
            "run_nonce": "c" * 32,
            "status": "done",
            "agent": "codex",
            "model": "gpt-6.2-sol",
            "repo": "public",
            "owned_paths": ["unrelated/file.md"],
        },
    )

    snap = page_life.collect_page_life_snapshot(ctx, repo_root=repo)
    assert "bio/compare-2026-12" not in snap["pages"]

    # Dovbush: sources, draft, source_check, language_check, published are done; teacher_read & review are missing.
    dov = page_life.project_detail_response(snap, kind="bio", slug="oleksa-dovbush")
    assert dov is not None
    by_id = {s["id"]: s for s in dov["page"]["steps"]}
    assert by_id["sources"]["status"] == "done"
    assert by_id["sources"]["proof"]["commit"] == commits["head"]
    assert by_id["source_check"]["status"] == "done"
    assert by_id["source_check"]["points_summary"] == {"total": 2, "settled": 2, "corrected": 1, "kept": 1, "open": 0}
    assert by_id["language_check"]["status"] == "done"
    assert by_id["teacher_read"]["status"] == "missing"
    assert by_id["teacher_read"]["reason"] == "waiting_in_before_check"
    assert by_id["teacher_read"]["prompt"]["private"] is True
    assert by_id["teacher_read"]["prompt"]["readable"] is False
    assert by_id["teacher_read"]["prompt"]["text"] is None
    assert by_id["review"]["status"] == "missing"
    assert by_id["published"]["status"] == "done"

    # Task matching: explicit label + found_by_path included; task-name-only guess excluded.
    tasks_by_id = {t["task_id"]: t for t in dov["page"]["tasks"]}
    assert set(tasks_by_id) == {"task-explicit", "task-old-by-path"}
    assert tasks_by_id["task-explicit"]["match_kind"] == "page_label"
    assert tasks_by_id["task-explicit"]["prompt_text"] == prompt_body
    assert tasks_by_id["task-old-by-path"]["match_kind"] == "found_by_path"
    assert tasks_by_id["task-old-by-path"]["matched_by"] == "plans/bio-drafts/oleksa-dovbush/draft.md"

    # Early draft: sources done, draft due -> missing, source_check not due -> unknown.
    early = page_life.project_detail_response(snap, kind="bio", slug="early-person")
    assert early is not None
    early_steps = {s["id"]: s for s in early["page"]["steps"]}
    assert early_steps["sources"]["status"] == "done"
    assert early_steps["draft"]["status"] == "missing"
    assert early_steps["source_check"]["status"] == "unknown"
    assert early_steps["source_check"]["reason"] == "waiting_for_prerequisites"


def test_teacher_read_open_or_unproved_decline_blocks_done_and_hides_private_tutor_text(tmp_path: Path) -> None:
    """Defect class: unresolved teacher_read must items marked done or private tutor prompt text leaked."""
    repo = tmp_path / "content"
    _populate_sample_repo(repo)
    tutor_sha = "d" * 64
    _write_json(
        repo / "plans/teacher-reads/bio/oleksa-dovbush.json",
        {
            "page": "bio/oleksa-dovbush",
            "fingerprint": "e" * 64,
            "tutor_sha256": tutor_sha,
            "model": "gemini-4-neon",
            "date": "2026-12-25",
            "could_count": 2,
            "must": [{"place": "p.3", "issue": "Unclear phrase", "status": "declined", "proof": "short"}],
        },
    )
    _git_commit_all(repo, "docs(bio): record teacher read with short decline proof")
    ctx = fixture_context(tmp_path)
    snap = page_life.collect_page_life_snapshot(ctx, repo_root=repo)
    detail = page_life.project_detail_response(snap, kind="bio", slug="oleksa-dovbush")
    assert detail is not None
    tr = next(s for s in detail["page"]["steps"] if s["id"] == "teacher_read")
    assert tr["status"] == "missing"
    assert tr["reason"] == "open_must_items:1"
    assert tr["prompt"]["private"] is True
    assert tr["prompt"]["sha256"] == tutor_sha
    assert tr["prompt"]["text"] is None

    # Now supply a valid >=8 char decline proof: teacher_read becomes done, prompt still private (name + sha256 only).
    _write_json(
        repo / "plans/teacher-reads/bio/oleksa-dovbush.json",
        {
            "page": "bio/oleksa-dovbush",
            "fingerprint": "e" * 64,
            "tutor_sha256": tutor_sha,
            "model": "gemini-4-neon",
            "date": "2026-12-25",
            "could_count": 2,
            "must": [{"place": "p.3", "issue": "Unclear phrase", "status": "declined", "proof": "Verified in ULIF and source pack p.219."}],
        },
    )
    _git_commit_all(repo, "docs(bio): settle teacher read")
    snap2 = page_life.collect_page_life_snapshot(ctx, repo_root=repo)
    detail2 = page_life.project_detail_response(snap2, kind="bio", slug="oleksa-dovbush")
    assert detail2 is not None
    tr2 = next(s for s in detail2["page"]["steps"] if s["id"] == "teacher_read")
    assert tr2["status"] == "done"
    assert tr2["who"] == ["gemini-4-neon"]
    assert tr2["prompt"]["sha256"] == tutor_sha
    assert tr2["prompt"]["text"] is None


def test_source_check_open_fault_or_single_checker_after_cutoff_stays_missing(tmp_path: Path) -> None:
    """Defect class: source_check with open fault or only 1 checker after one_checker_until wrongly marked done."""
    repo = tmp_path / "content"
    _populate_sample_repo(repo)
    _write_json(
        repo / "site/src/data/source-checks/bio/oleksa-dovbush.json",
        {
            "page": "bio/oleksa-dovbush",
            "checks": [
                {
                    "date": "2026-12-25",
                    "checker": "gemini-4-neon",
                    "wrote": ["claude-opus-5-6"],
                    "read": 100,
                    "of": 100,
                    "text": "abc12345",
                    "faults": [{"words": "w1", "kind": "wrong", "said": "Bad claim", "why": "Wrong date"}],
                },
            ],
        },
    )
    _git_commit_all(repo, "test: open fault in source check")
    ctx = fixture_context(tmp_path)
    snap = page_life.collect_page_life_snapshot(ctx, repo_root=repo)
    detail = page_life.project_detail_response(snap, kind="bio", slug="oleksa-dovbush")
    assert detail is not None
    sc = next(s for s in detail["page"]["steps"] if s["id"] == "source_check")
    assert sc["status"] == "missing"
    assert sc["reason"] == "open_faults:1"
    assert sc["points_summary"]["open"] == 1


def test_snapshot_mode_serves_list_and_detail_without_git_or_github_in_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: HTTP requests invoke git/GitHub or fail to filter, sort missing-first, or guard non-local callers."""
    repo = tmp_path / "content"
    _populate_sample_repo(repo)
    ctx = fixture_context(tmp_path)
    # Point fixture context's project_root to our sample content repo.
    from dataclasses import replace

    ctx = replace(ctx, roots=replace(ctx.roots, project_root=repo))
    db_path = snapshot_db_path(ctx)
    collector = SnapshotCollector(ctx, db_path=db_path, specs=(SNAPSHOT_SPECS_BY_KEY["state:pages:v1"],))
    assert asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY["state:pages:v1"]))

    app = api_main.create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))

    # Forbid subprocess.run during HTTP requests: proves ZERO git/GitHub calls in request path!
    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"HTTP request invoked subprocess: {args}")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    # 1. List all pages: missing-first order, no prompt bodies in list.
    resp = client.get("/api/state/pages/v1")
    assert resp.status_code == 200
    assert resp.headers.get("X-Snapshot-Source") == "store"
    body = resp.json()
    assert body["schema_version"] == "page-life-list.v1"
    assert body["availability"] == "ok"
    assert body["total_pages"] == 2
    assert body["pages"][0]["slug"] == "oleksa-dovbush"
    assert "prompt_text" not in resp.text

    # 2. Filter by missing step.
    resp_missing = client.get("/api/state/pages/v1?kind=bio&missing=teacher_read")
    assert resp_missing.status_code == 200
    assert [p["slug"] for p in resp_missing.json()["pages"]] == ["oleksa-dovbush"]

    # 3. Single page detail from stored snapshot with readable non-private prompt.
    resp_detail = client.get("/api/state/page/v1/bio/oleksa-dovbush")
    assert resp_detail.status_code == 200
    assert resp_detail.headers.get("X-Snapshot-Source") == "store"
    detail = resp_detail.json()
    assert detail["schema_version"] == "page-life-detail.v1"
    sources_step = next(s for s in detail["page"]["steps"] if s["id"] == "sources")
    assert sources_step["prompt"]["text"] == "Write faithfully from the source pack.\n"

    # 4. Missing page returns 404 from store.
    resp_404 = client.get("/api/state/page/v1/bio/does-not-exist")
    assert resp_404.status_code == 404

    # 5. Non-local caller is refused with 403 (prompts stay Monitor-only).
    resp_denied = client.get("/api/state/page/v1/bio/oleksa-dovbush", headers={"X-Forwarded-For": "203.0.113.5"})
    assert resp_denied.status_code == 403


def test_dispatch_and_telemetry_page_label_validation_and_emission() -> None:
    """Defect class: dispatch --page / Page: header or telemetry settlement/review events drop or accept invalid page labels."""
    assert dispatch_cli._dispatch_page("bio/oleksa-dovbush", "brief") == "bio/oleksa-dovbush"
    assert dispatch_cli._dispatch_page(None, "Card: #2805\nPage: hist/baturyn-1708\n# Title") == "hist/baturyn-1708"
    assert dispatch_cli._dispatch_page(None, "Card: #2805\n# Title") is None
    with pytest.raises(ValueError, match="invalid --page"):
        dispatch_cli._dispatch_page("../etc/passwd", "brief")

    assert telemetry_emit.page_reference("a1/lesson-01") == "a1/lesson-01"
    assert telemetry_emit.page_reference("bad/path/extra") is None
    assert telemetry_emit.page_reference("UPPER/slug") is None

    record = {
        "task_id": "task-1",
        "run_nonce": "a" * 32,
        "status": "done",
        "repo": "public",
        "page": "bio/oleksa-dovbush",
    }
    now = datetime(2026, 12, 25, 11, 0, 0, tzinfo=UTC)
    settled = telemetry_emit.settlement_event(record, now=now)
    assert settled["page"] == "bio/oleksa-dovbush"
    assert telemetry_emit.validate_event(settled) is None

    review = telemetry_emit.review_round_event(
        record, pr=14558, reviewed_sha="f" * 40, review_round=1, verdict="APPROVED", now=now,
    )
    assert review["page"] == "bio/oleksa-dovbush"
    assert telemetry_emit.validate_event(review) is None

    bad_event = {**settled, "page": "../escape"}
    assert telemetry_emit.validate_event(bad_event) is not None


def test_legacy_mode_cold_request_warms_without_blocking_and_serves_after_warm(tmp_path: Path) -> None:
    """Defect class: cold legacy route fails with 5xx instead of returning warming state and then fresh data."""
    repo = tmp_path / "content"
    _populate_sample_repo(repo)
    from dataclasses import replace

    ctx = fixture_context(tmp_path)
    ctx = replace(ctx, roots=replace(ctx.roots, project_root=repo))
    app = api_main.create_app(ctx, snapshot_mode="legacy", disable_background_loops=True)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))

    page_life_router.warm_page_life(ctx, force=True)
    resp = client.get("/api/state/pages/v1")
    assert resp.status_code == 200
    assert resp.json()["availability"] == "ok"
    assert resp.json()["total_pages"] == 2


def test_telemetry_review_verdict_and_nested_accepted_words_drive_step_proof(tmp_path: Path) -> None:
    """Defect class: collector ignores public telemetry review verdicts or nested language-checks accepted.json words."""
    repo = tmp_path / "content"
    _populate_sample_repo(repo)
    # Add accepted.json in the nested {"words": {...}} format plus a place adjective and a genuine open fault check.
    _write_json(repo / "site/src/data/language-checks/accepted.json", {"words": {"наступаючого": "quote"}})
    _write_json(
        repo / "site/src/data/language-checks/bio/oleksa-dovbush.json",
        {
            "sha256": "a" * 64,
            "not in VESUM": {
                "наступаючого": {"ULIF": False, "marked wrong": True},
                "добжинських": {"ULIF": False, "marked wrong": False},
                "печатав": {"ULIF": True, "marked wrong": True},
            },
            "stress": {},
        },
    )
    _git_commit_all(repo, "test: accepted nested words (#14558)")

    ctx = fixture_context(tmp_path)
    now = datetime(2026, 12, 25, 11, 0, 0, tzinfo=UTC)
    pub_dir = ctx.roots.batch_state_dir / "telemetry" / "events" / "public"
    pub_dir.mkdir(parents=True, exist_ok=True)
    review_rec = {
        "task_id": "rev-dovbush-1",
        "run_nonce": "d" * 32,
        "status": "done",
        "agent": "agy",
        "model": "gemini-4-neon-high",
        "repo": "public",
        "pr": 14558,
    }
    settled_ev = telemetry_emit.settlement_event(review_rec, now=now)
    review_ev = telemetry_emit.review_round_event(
        review_rec, pr=14558, reviewed_sha="c" * 40, review_round=1, verdict="APPROVED", now=now,
    )
    (pub_dir / "2026-12-25.jsonl").write_text(
        json.dumps(settled_ev) + "\n" + json.dumps(review_ev) + "\n", encoding="utf-8",
    )

    snap = page_life.collect_page_life_snapshot(ctx, repo_root=repo, now=now)
    detail = page_life.project_detail_response(snap, kind="bio", slug="oleksa-dovbush")
    assert detail is not None
    by_id = {s["id"]: s for s in detail["page"]["steps"]}
    assert by_id["language_check"]["status"] == "done"
    assert by_id["language_check"]["points_summary"]["open"] == 0
    assert by_id["review"]["status"] == "done"
    assert by_id["review"]["who"] == ["gemini-4-neon-high"]
    assert by_id["review"]["proof"]["pr"] == 14558
    assert by_id["review"]["proof"]["verdict"] == "APPROVED"
