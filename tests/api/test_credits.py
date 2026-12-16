"""Monitor API tests for GET /api/credits (#2336)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY
from lu_machinery.credits.schema import (
    ROW_SCHEMA,
    canonical_row_line,
    findings_attempt_digest,
    format_summary_json,
    reduce_summary,
    sha256_bytes,
    task_record_digest,
)
from lu_machinery.review import findings_db

SHA1 = "a" * 40
MANIFEST_SHA = "b" * 64


def _build_fixture_product(root: Path, batch_state: Path) -> tuple[Path, Path]:
    checkout = root / "kube-dojo"
    checkout.mkdir(parents=True)
    surfaces = {
        "schema": "credits_surfaces.v1",
        "credits_dir": "credits",
        "summary_file": "credits/summary.json",
        "surfaces": [
            {
                "surface": "daily-pack",
                "page_pattern": r"^src/data/daily/(?P<page>[a-z0-9][a-z0-9._-]*)\.ts$",
                "record_dir": "credits/daily",
                "record_paths": [],
            },
            {
                "surface": "a1-lesson",
                "page_pattern": r"^site/src/content/docs/a1/(?P<page>[^/]+/[0-9]+)\.mdx$",
                "record_dir": "credits/a1",
                "findings_level": "a1",
                "record_paths": [],
            },
        ],
    }
    (checkout / "credits").mkdir()
    (checkout / "credits" / "surfaces.v1.json").write_text(json.dumps(surfaces, indent=2) + "\n", encoding="utf-8")

    # Daily pack + task record store evidence.
    pack_file = checkout / "src" / "data" / "daily" / "pack-1.ts"
    pack_file.parent.mkdir(parents=True)
    pack_bytes = b"export const pack = 1;\n"
    pack_sha = sha256_bytes(pack_bytes)
    pack_file.write_bytes(pack_bytes)

    task_record = {
        "task_id": "task-pack-1",
        "model": "gpt-6.2-sol",
        "resolved_model": "gpt-6.2-sol",
        "resolved_model_known": True,
        "repository": "kube-dojo/kube-dojo.github.io",
        "status": "done",
        "started_at": "2026-12-08T09:00:00Z",
        "finished_at": "2026-12-08T09:05:00Z",
        "worktree_path": "/home/secret-user/private-path",
    }
    tasks_dir = batch_state / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / "task-pack-1.json").write_text(json.dumps(task_record), encoding="utf-8")

    pack_writer = {
        "schema": ROW_SCHEMA,
        "surface": "daily-pack",
        "page": "pack-1",
        "role": "writer",
        "model": "gpt-6.2-sol",
        "family": "openai",
        "verdict": None,
        "round": 0,
        "task": "task-pack-1",
        "pr": 10,
        "commit": SHA1,
        "date": "2026-12-08",
        "page_sha256": pack_sha,
        "checked_head": None,
        "checked_sha256": None,
        "evidence": {
            "kind": "store",
            "store": "task_record",
            "key": "task-pack-1",
            "sha256": task_record_digest(task_record),
        },
    }
    pack_reviewer = {
        "schema": ROW_SCHEMA,
        "surface": "daily-pack",
        "page": "pack-1",
        "role": "reviewer",
        "model": "claude-opus-5-5",
        "family": "anthropic",
        "verdict": "APPROVED",
        "round": 1,
        "task": "rv-pack-1",
        "pr": 10,
        "commit": SHA1,
        "date": "2026-12-08",
        "page_sha256": pack_sha,
        "checked_head": SHA1,
        "checked_sha256": pack_sha,
        "evidence": {
            "kind": "verdict",
            "repository": "kube-dojo/kube-dojo.github.io",
            "pr": 10,
            "head": SHA1,
            "task": "rv-pack-1",
        },
    }
    (checkout / "credits" / "daily").mkdir()
    (checkout / "credits" / "daily" / "pack-1.jsonl").write_text(
        canonical_row_line(pack_writer) + "\n" + canonical_row_line(pack_reviewer) + "\n",
        encoding="utf-8",
    )

    # A1 lesson + findings_db store evidence.
    lesson_file = checkout / "site" / "src" / "content" / "docs" / "a1" / "who-am-i" / "1.mdx"
    lesson_file.parent.mkdir(parents=True)
    lesson_bytes = b"# Lesson 1\n"
    lesson_sha = sha256_bytes(lesson_bytes)
    lesson_file.write_bytes(lesson_bytes)

    db_file = batch_state / "review-findings" / "a1.sqlite"
    attempt_row = {
        "review_id": "rev-a1",
        "attempt_id": "att-1",
        "kind": "lesson",
        "level": "a1",
        "slug": "who-am-i",
        "lesson_n": 1,
        "manifest_sha256": MANIFEST_SHA,
        "reviewer_model": "claude-opus-5-5",
        "reviewer_family": "anthropic",
        "harness": "claude",
        "role": "first",
        "verdict": "APPROVE",
        "validated_at": "2026-12-08T15:00:00Z",
        "task_id": "a1-rev-1",
    }
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(conn, attempt_row)
    finally:
        conn.close()

    a1_verifier = {
        "schema": ROW_SCHEMA,
        "surface": "a1-lesson",
        "page": "who-am-i/1",
        "role": "verifier",
        "model": "claude-opus-5-5",
        "family": "anthropic",
        "verdict": "APPROVE",
        "round": 1,
        "task": "a1-rev-1",
        "pr": None,
        "commit": None,
        "date": "2026-12-08",
        "page_sha256": lesson_sha,
        "checked_head": MANIFEST_SHA,
        "checked_sha256": lesson_sha,
        "evidence": {
            "kind": "store",
            "store": "findings_db",
            "key": "a1/rev-a1/att-1",
            "sha256": findings_attempt_digest(attempt_row),
        },
    }
    (checkout / "credits" / "a1" / "who-am-i").mkdir(parents=True)
    (checkout / "credits" / "a1" / "who-am-i" / "1.jsonl").write_text(
        canonical_row_line(a1_verifier) + "\n",
        encoding="utf-8",
    )

    summary = reduce_summary({
        "daily-pack/pack-1": [pack_writer, pack_reviewer],
        "a1-lesson/who-am-i/1": [a1_verifier],
    })
    (checkout / "credits" / "summary.json").write_text(format_summary_json(summary), encoding="utf-8")
    return checkout, pack_file


def test_credits_api_serves_counts_page_rows_store_resolution_and_refusals(tmp_path: Path) -> None:
    """Defect class: /api/credits serves unconfigured repos, misses stale checkout edits, fails store verification or leaks host paths."""
    ctx = fixture_context(tmp_path)
    _checkout, pack_file = _build_fixture_product(tmp_path, ctx.roots.batch_state_dir)
    client = TestClient(create_app(ctx, product=EMPTY))

    # Parameter-free GET lists public configured repos without 5xx or host paths.
    index = client.get("/api/credits")
    assert index.status_code == 200
    assert index.headers["cache-control"] == "no-store"
    configured_keys = {item["key"] for item in index.json()["configured_repos"]}
    assert {"kube-dojo", "public"}.issubset(configured_keys)

    # Unconfigured repository -> 404 credits_not_configured.
    unconfigured = client.get("/api/credits", params={"repo": "machinery"})
    assert unconfigured.status_code == 404
    assert unconfigured.json()["error"] == "credits_not_configured"

    # Unknown repository -> 404 unknown_repo.
    unknown = client.get("/api/credits", params={"repo": "no/such-repo"})
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "unknown_repo"

    # Surface counts (fresh checkout: stale == 0).
    counts_resp = client.get("/api/credits", params={"repo": "kube-dojo"})
    assert counts_resp.status_code == 200
    body = counts_resp.json()
    assert body["surfaces"]["daily-pack"] == {
        "total": 1,
        "writer_named": 1,
        "reviser_named": 0,
        "checker_named": 1,
        "incomplete": 0,
        "stale": 0,
    }
    assert body["surfaces"]["a1-lesson"]["checker_named"] == 1

    # Editing the page in the checkout makes stale rise to 1 live.
    pack_file.write_bytes(b"export const pack = 2;\n")
    stale_resp = client.get("/api/credits", params={"repo": "kube-dojo"})
    assert stale_resp.status_code == 200
    assert stale_resp.json()["surfaces"]["daily-pack"]["stale"] == 1

    # Page detail resolves task_record store reference without leaking storage path.
    pack_detail = client.get("/api/credits", params={"repo": "kube-dojo", "page": "daily-pack/pack-1"})
    assert pack_detail.status_code == 200
    assert "/home/" not in pack_detail.text
    assert str(tmp_path) not in pack_detail.text
    detail_json = pack_detail.json()
    assert detail_json["stale"] is True
    writer_row = detail_json["rows"][0]
    assert writer_row["store_resolution"] == {
        "present": True,
        "record": {
            "model": "gpt-6.2-sol",
            "verdict": None,
            "task": "task-pack-1",
            "time": "2026-12-08T09:05:00Z",
        },
    }

    # Page detail resolves findings_db store reference cleanly without paths.
    a1_detail = client.get("/api/credits", params={"repo": "kube-dojo", "page": "a1-lesson/who-am-i/1"})
    assert a1_detail.status_code == 200
    assert str(tmp_path) not in a1_detail.text
    verifier_row = a1_detail.json()["rows"][0]
    assert verifier_row["store_resolution"] == {
        "present": True,
        "record": {
            "model": "claude-opus-5-5",
            "verdict": "APPROVE",
            "task": "a1-rev-1",
            "time": "2026-12-08T15:00:00Z",
        },
    }

    # Path traversal in page param is refused with 400.
    bad_page = client.get("/api/credits", params={"repo": "kube-dojo", "page": "daily-pack/../summary"})
    assert bad_page.status_code == 400
    assert bad_page.json()["error"] == "invalid_page"


def test_list_checkout_files_uses_git_ls_files_ignoring_worktrees_and_node_modules(tmp_path: Path) -> None:
    """Defect class (F8): rglob("*") walks .worktrees and node_modules on every Monitor read or offline check."""
    import subprocess

    from lu_machinery.common.git_context import sanitized_git_env
    from lu_machinery.credits.check import list_checkout_files

    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=sanitized_git_env(), timeout=30)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Fixture"], check=True, env=sanitized_git_env(), timeout=30)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "f@example.invalid"], check=True, env=sanitized_git_env(), timeout=30)
    (repo / ".gitignore").write_text(".worktrees/\nnode_modules/\n", encoding="utf-8")
    (repo / "src" / "data" / "daily").mkdir(parents=True)
    (repo / "src" / "data" / "daily" / "tracked.ts").write_text("export const x = 1;\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", ".gitignore", "src/data/daily/tracked.ts"], check=True, env=sanitized_git_env(), timeout=30)
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], check=True, env=sanitized_git_env(), timeout=30)

    # Ignored heavy directories that would slow down rglob("*").
    wt = repo / ".worktrees" / "dispatch" / "worker" / "src" / "data" / "daily"
    wt.mkdir(parents=True)
    (wt / "copy.ts").write_text("x", encoding="utf-8")
    nm = repo / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "index.js").write_text("x", encoding="utf-8")

    tracked_only = list_checkout_files(repo, include_untracked=False)
    assert "src/data/daily/tracked.ts" in tracked_only
    assert not any(p.startswith((".worktrees/", "node_modules/")) for p in tracked_only)

    with_untracked = list_checkout_files(repo, include_untracked=True)
    assert "src/data/daily/tracked.ts" in with_untracked
    assert not any(p.startswith((".worktrees/", "node_modules/")) for p in with_untracked)
