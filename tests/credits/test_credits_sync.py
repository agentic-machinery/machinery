"""Sync writer, idempotency, record-path resolvers, off-Git findings DB and recorder tests (#2336)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api import model_stats_rows
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.credits.__main__ import main as credits_cli_main
from lu_machinery.credits.check import check_repo
from lu_machinery.credits.schema import CreditsError, sha256_bytes
from lu_machinery.credits.sync import sync_repo
from lu_machinery.review import findings_db, record_cf_verdict


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=sanitized_git_env(),
        timeout=30,
    ).stdout.strip()


def _write_task(task_root: Path, *, task_id: str, agent: str, model: str, repository: str) -> None:
    task_root.mkdir(parents=True, exist_ok=True)
    record = {
        "task_id": task_id,
        "agent": agent,
        "model": model,
        "resolved_model": model,
        "resolved_model_known": True,
        "repository": repository,
        "status": "done",
        "started_at": "2026-12-08T10:00:00Z",
        "finished_at": "2026-12-08T10:05:00Z",
    }
    (task_root / f"{task_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def test_sync_idempotent_on_fixture_product_with_all_sources(tmp_path: Path) -> None:
    """Defect class: repeated sync appends duplicate rows or misses record-path, findings_db, archive or ambiguous-writer rows."""
    repo_slug = "kube-dojo/kube-dojo.github.io"
    repo = tmp_path / "product"
    batch_state = tmp_path / "batch_state"
    task_root = batch_state / "tasks"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "user.name", "Fixture Person Never Read")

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
            },
            {
                "surface": "kubedojo-page",
                "page_pattern": r"^src/content/docs/(?P<page>.+)\.md$",
                "record_dir": "credits/pages",
                "record_paths": [
                    {"path": "docs/content-upgrade/page-reviews.json", "resolver": "kubedojo_ledger"},
                ],
            },
            {
                "surface": "a1-lesson",
                "page_pattern": r"^site/src/content/docs/a1/(?P<page>[^/]+/[0-9]+)\.mdx$",
                "record_dir": "credits/a1",
                "findings_level": "a1",
                "record_paths": [
                    {
                        "pattern": r"^curriculum/l2-uk-en/evidence/a1/_state/(?P<slug>[^/]+)/lesson-(?P<lesson>[0-9]+)\..+$",
                        "resolver": "a1_lesson_state",
                    }
                ],
            },
            {
                "surface": "a1-v1-lesson",
                "page_pattern": r"^site/src/content/docs/a1-v1/(?P<page>[^/]+)\.mdx$",
                "exclude_pages": ["index"],
                "record_dir": "credits/a1-v1",
                "archive_adapter": {
                    "kind": "archived_dispatch",
                    "path_template": "curriculum/l2-uk-en/_archive/a1-backup/orchestration/{page}/dispatch",
                },
                "record_paths": [],
            },
        ],
    }
    (repo / "credits").mkdir(parents=True)
    (repo / "credits" / "surfaces.v1.json").write_text(json.dumps(surfaces, indent=2) + "\n", encoding="utf-8")
    _git(repo, "add", "credits/surfaces.v1.json")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add surface map")

    # 1. Daily pack created by gpt-6.2-sol (X-Agent + task record), approved by claude-opus-5-5 in publications.jsonl.
    _write_task(task_root, task_id="task-w1", agent="codex", model="gpt-6.2-sol", repository=repo_slug)
    _write_task(task_root, task_id="task-r1", agent="claude", model="claude-opus-5-5", repository=repo_slug)
    pack_file = repo / "src" / "data" / "daily" / "ztt-module-0.1.ts"
    pack_file.parent.mkdir(parents=True)
    pack_v1 = b"export const v = 1;\n"
    pack_file.write_bytes(pack_v1)
    _git(repo, "add", str(pack_file.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add ztt (#101)\n\nX-Agent: codex/task-w1")
    commit_101 = _git(repo, "rev-parse", "HEAD")

    model_stats_rows.record_publications(
        batch_state,
        [
            model_stats_rows.publication(
                task_id="rv-101",
                repository=repo_slug,
                pr=101,
                head=commit_101,
                verdict="APPROVED",
                published_at="2026-12-08T10:10:00Z",
                reviewer_model="claude-opus-5-5",
                reviewer_family="anthropic",
                author_models=["gpt-6.2-sol"],
            )
        ],
    )

    # 2. Daily pack revised by claude-opus-5-5, approved by gpt-6.2-sol via PR comment (with earlier CHANGES_REQUESTED).
    pack_v2 = b"export const v = 2;\n"
    pack_file.write_bytes(pack_v2)
    _git(repo, "add", str(pack_file.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fix: revise ztt (#102)\n\nX-Agent: claude/task-r1")
    commit_102 = _git(repo, "rev-parse", "HEAD")
    earlier_head = "e" * 40
    fake_comments = {
        102: [
            {
                "created_at": "2026-12-08T11:00:00Z",
                "updated_at": "2026-12-08T11:00:00Z",
                "author_association": "OWNER",
                "html_url": f"https://github.com/{repo_slug}/pull/102#issuecomment-1001",
                "body": (
                    "### Cross-family review\n"
                    f"head: {earlier_head}\n"
                    "VERDICT: CHANGES_REQUESTED\n"
                    "Reviewer model: gemini-4-neon-high\n"
                    "Authored by: claude-opus-5-5\n"
                    "Task id: rv-102-r1\n"
                ),
            },
            {
                "created_at": "2026-12-08T12:00:00Z",
                "updated_at": "2026-12-08T12:00:00Z",
                "author_association": "OWNER",
                "html_url": f"https://github.com/{repo_slug}/pull/102#issuecomment-1002",
                "body": (
                    "### Cross-family review\n"
                    f"head: {commit_102}\n"
                    "VERDICT: APPROVED\n"
                    "Reviewer model: gpt-6.2-sol\n"
                    "Authored by: claude-opus-5-5\n"
                    "Task id: rv-102-r2\n"
                ),
            },
        ],
    }

    # 3. Multi-author add commit -> ambiguous_record writer row.
    multi_pack = repo / "src" / "data" / "daily" / "multi-author.ts"
    multi_pack.write_bytes(b"export const m = 1;\n")
    _git(repo, "add", str(multi_pack.relative_to(repo)))
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "feat: multi (#103)\n\nX-Agent: codex/task-w1\nX-Agent: claude/task-r1",
    )

    # 4. KubeDojo page + receipt-only acceptance commit touching ONLY page-reviews.json.
    kd_page = repo / "src" / "content" / "docs" / "k8s" / "pods.md"
    kd_page.parent.mkdir(parents=True)
    kd_bytes = b"# Pods\n"
    kd_digest = sha256_bytes(kd_bytes)
    kd_page.write_bytes(kd_bytes)
    _git(repo, "add", str(kd_page.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "import pods")

    ledger = repo / "docs" / "content-upgrade" / "page-reviews.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(
        json.dumps(
            {
                "pages": [
                    {
                        "path": "k8s/pods.md",
                        "source_acceptance": {
                            "page_digest": kd_digest,
                            "author": {"identity": "gpt-6.2-sol"},
                            "verifier": {"identity": "gemini-4-neon-high"},
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    _git(repo, "add", str(ledger.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "chore: record acceptance (#104)")

    # 5. A1 lesson + writer metadata + off-Git findings DB attempt (64-hex checked_head).
    a1_page = repo / "site" / "src" / "content" / "docs" / "a1" / "who-am-i" / "1.mdx"
    a1_page.parent.mkdir(parents=True)
    a1_bytes = b"# Lesson 1\n"
    a1_sha = sha256_bytes(a1_bytes)
    a1_page.write_bytes(a1_bytes)
    writer_yaml = repo / "curriculum" / "l2-uk-en" / "evidence" / "a1" / "_state" / "who-am-i" / "lesson-1.writer.yaml"
    writer_yaml.parent.mkdir(parents=True)
    writer_yaml.write_text(
        f"model: gpt-6.2-sol\ntask_id: task-w1\nlesson_sha256: {a1_sha}\n",
        encoding="utf-8",
    )
    _git(repo, "add", str(a1_page.relative_to(repo)), str(writer_yaml.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add a1 lesson (#105)\n\nX-Agent: codex/task-w1")

    # 6. A1 v1 archived dispatch page with legacy uncataloged writer + archived review.
    a1v1_page = repo / "site" / "src" / "content" / "docs" / "a1-v1" / "greetings.mdx"
    a1v1_page.parent.mkdir(parents=True)
    a1v1_page.write_bytes(b"# Greetings\n")
    arch_dir = repo / "curriculum" / "l2-uk-en" / "_archive" / "a1-backup" / "orchestration" / "greetings" / "dispatch"
    arch_dir.mkdir(parents=True)
    (arch_dir / "01-write-meta.json").write_text(
        json.dumps({"phase": "write", "agent": "claude-tools (claude-opus-4-6)", "ok": True, "finished_at": "2026-04-01T00:00:00Z"}),
        encoding="utf-8",
    )
    (arch_dir / "02-review-meta.json").write_text(
        json.dumps({"phase": "review", "agent": "codex (gpt-6.2-sol)", "ok": True, "finished_at": "2026-04-02T00:00:00Z"}),
        encoding="utf-8",
    )
    _git(repo, "add", str(a1v1_page.relative_to(repo)), str(arch_dir.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "archive a1-v1")

    # Seed fixture A1 findings DB + real on-disk manifest YAML (no injected manifest_pins).
    db_file = batch_state / "review-findings" / "a1.sqlite"
    manifest_file = batch_state / "review-receipts" / "rev-1" / "manifest.yaml"
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_bytes = f"kind: lesson\ninputs:\n  lesson:\n    sha256: {a1_sha}\n".encode()
    manifest_file.write_bytes(manifest_bytes)
    manifest_sha = sha256_bytes(manifest_bytes)
    (batch_state / "review-receipts" / "rev-2").mkdir(parents=True, exist_ok=True)
    (batch_state / "review-receipts" / "rev-2" / "manifest.yaml").write_bytes(manifest_bytes)
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-1",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "who-am-i",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-08T15:00:00Z",
                    "task_id": "a1-rev-1",
                },
            )
    finally:
        conn.close()

    # First sync run.
    first = sync_repo(
        repo,
        repo_slug=repo_slug,
        repo_key="kube-dojo",
        batch_state_dir=batch_state,
        pr_comments_fetcher=lambda _slug, pr: fake_comments.get(pr, []),
        github_blob_fetcher=lambda _slug, ref, _path: pack_v1 if ref == earlier_head else None,
    )
    assert first.rows_appended > 0
    assert first.summary_changed is True

    # Offline check must pass after sync!
    chk = check_repo(repo)
    assert chk.ok is True, chk.errors

    # Verify exact summary semantics across all 4 surfaces.
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert "watermarks" not in summary
    assert summary["pages"]["daily-pack/ztt-module-0.1"] == {
        "writer": "gpt-6.2-sol",
        "revisers": ["claude-opus-5-5"],
        "checkers": ["gpt-6.2-sol"],
        "incomplete": False,
        "page_sha256": sha256_bytes(pack_v2),
    }
    assert summary["pages"]["daily-pack/multi-author"]["writer"] is None
    assert summary["pages"]["daily-pack/multi-author"]["incomplete"] is True
    assert summary["pages"]["kubedojo-page/k8s/pods"]["revisers"] == ["gpt-6.2-sol"]
    assert summary["pages"]["kubedojo-page/k8s/pods"]["checkers"] == ["gemini-4-neon"]
    assert summary["pages"]["a1-lesson/who-am-i/1"]["writer"] == "gpt-6.2-sol"
    assert summary["pages"]["a1-lesson/who-am-i/1"]["checkers"] == ["claude-opus-5-5"]
    assert summary["pages"]["a1-v1-lesson/greetings"]["writer"] is None
    assert summary["pages"]["a1-v1-lesson/greetings"]["checkers"] == []
    assert summary["pages"]["a1-v1-lesson/greetings"]["incomplete"] is True

    # Verify findings_db row used 64-hex checked_head and store evidence.
    a1_rows = [json.loads(line) for line in (repo / "credits" / "a1" / "who-am-i" / "1.jsonl").read_text().splitlines()]
    verifiers = [r for r in a1_rows if r["role"] == "verifier"]
    assert len(verifiers) == 1
    assert verifiers[0]["checked_head"] == manifest_sha
    assert verifiers[0]["checked_sha256"] == a1_sha
    assert verifiers[0]["evidence"]["kind"] == "store"
    assert verifiers[0]["evidence"]["store"] == "findings_db"

    # Never leaked Git author name anywhere in credits/.
    for path in (repo / "credits").rglob("*"):
        if path.is_file():
            assert "Fixture Person Never Read" not in path.read_text(encoding="utf-8")

    # Second sync run MUST be a complete no-op (0 rows appended, identical file bytes).
    before = _snapshot_tree(repo)
    second = sync_repo(
        repo,
        repo_slug=repo_slug,
        repo_key="kube-dojo",
        batch_state_dir=batch_state,
        pr_comments_fetcher=lambda _slug, pr: fake_comments.get(pr, []),
        github_blob_fetcher=lambda _slug, ref, _path: pack_v1 if ref == earlier_head else None,
    )
    assert second.rows_appended == 0
    assert second.summary_changed is False
    assert _snapshot_tree(repo) == before

    # New off-Git findings_db attempt with NO new Git commit is picked up via local watermark!
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-2",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "who-am-i",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "gemini-4-neon-high",
                    "reviewer_family": "google",
                    "harness": "agy",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T10:00:00Z",
                    "task_id": "a1-rev-2",
                },
            )
    finally:
        conn.close()

    third = sync_repo(
        repo,
        repo_slug=repo_slug,
        repo_key="kube-dojo",
        batch_state_dir=batch_state,
        use_github=False,
    )
    assert third.rows_appended == 1
    assert third.pages_updated == ("a1-lesson/who-am-i/1",)
    assert check_repo(repo).ok is True


def test_recorder_publication_includes_model_fields_and_legacy_rows_stay_valid(tmp_path: Path) -> None:
    """Defect class: new publications.jsonl rows omit reviewer/author model fields or reject legacy rows without them."""
    head = "f" * 40
    comment_body = record_cf_verdict.build_comment(
        sha=head,
        task_id="rv-pub-1",
        started="2026-12-08T10:00:00.000000+00:00",
        verdict="APPROVED",
        model="claude-opus-5-5",
        family="anthropic",
        reply="ok",
        author_models=("gpt-6.2-sol", "gemini-4-neon-high"),
        effort="high",
    )
    comment = {"body": comment_body, "created_at": "2026-12-08T10:05:00Z"}
    entry, reason = record_cf_verdict.publication_of("kube-dojo/kube-dojo.github.io", 42, comment)
    assert reason == "" and entry is not None
    assert entry["reviewer_model"] == "claude-opus-5-5"
    assert entry["reviewer_family"] == "anthropic"
    assert entry["author_models"] == ["gemini-4-neon", "gpt-6.2-sol"]

    legacy = model_stats_rows.publication(
        task_id="rv-pub-legacy",
        repository="kube-dojo/kube-dojo.github.io",
        pr=41,
        head=head,
        verdict="APPROVED",
        published_at="2026-12-07T10:00:00Z",
    )
    assert "reviewer_model" not in legacy
    assert model_stats_rows.record_publications(tmp_path, [legacy, entry]) == 2
    by_task, counts = model_stats_rows.read_publications(tmp_path)
    assert counts["lines"] == 2
    assert counts["malformed_lines"] == 0
    assert by_task["rv-pub-1"][0]["reviewer_model"] == "claude-opus-5-5"
    assert by_task["rv-pub-legacy"][0]["pr"] == 41

    # Public author-attribution helper resolves a commit trailer through task records.
    task_root = tmp_path / "tasks"
    _write_task(task_root, task_id="task-attr-1", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")
    attributed = record_cf_verdict.attribute_commit_authors(
        {"sha": head, "commit": {"message": "feat: x\n\nX-Agent: codex/task-attr-1"}, "parents": []},
        repository="kube-dojo/kube-dojo.github.io",
        task_root=task_root,
        base_sha=lambda: "",
    )
    assert len(attributed) == 1
    assert attributed[0].author_models == ("gpt-6.2-sol",)


def test_cli_sync_refuses_unconfigured_repo_and_check_exits_nonzero_on_failure(tmp_path: Path, capsys) -> None:
    """Defect class: CLI sync accepts an unconfigured repository or check returns exit 0 on stale summary."""
    code = credits_cli_main(["sync", "--repo", "machinery", "--repo-root", str(tmp_path), "--dry-run"])
    assert code == 1
    err_payload = json.loads(capsys.readouterr().err)
    assert err_payload["error"] == "credits_not_configured"

    code_chk = credits_cli_main(["check", "--repo-root", str(tmp_path)])
    assert code_chk == 1
    err_chk = json.loads(capsys.readouterr().err)
    assert err_chk["error"] == "credits_map_missing"


def test_sync_falls_back_to_pr_comment_author_when_trailer_task_record_missing(tmp_path: Path) -> None:
    """Defect class: an X-Agent trailer whose task record is absent on disk emits model=null instead of falling back to PR comment author."""
    repo_slug = "kube-dojo/kube-dojo.github.io"
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "user.name", "Fixture")
    (repo / "credits").mkdir()
    (repo / "credits" / "surfaces.v1.json").write_text(
        json.dumps(
            {
                "schema": "credits_surfaces.v1",
                "credits_dir": "credits",
                "summary_file": "credits/summary.json",
                "surfaces": [
                    {
                        "surface": "daily-pack",
                        "page_pattern": r"^src/data/daily/(?P<page>[a-z0-9][a-z0-9._-]*)\.ts$",
                        "record_dir": "credits/daily",
                        "record_paths": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pack = repo / "src" / "data" / "daily" / "pack-archived.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const p = 1;\n")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "feat: add archived pack (#501)\n\nX-Agent: codex/missing-archived-task",
    )
    commit_sha = _git(repo, "rev-parse", "HEAD")

    comments = [
        {
            "created_at": "2026-12-08T10:00:00Z",
            "updated_at": "2026-12-08T10:00:00Z",
            "author_association": "OWNER",
            "html_url": f"https://github.com/{repo_slug}/pull/501#issuecomment-50101",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol\n"
                "Task id: rv-501-r1\n"
            ),
        }
    ]
    res = sync_repo(
        repo,
        repo_slug=repo_slug,
        batch_state_dir=tmp_path / "empty_state",
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert res.rows_appended == 2
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["daily-pack/pack-archived"]["writer"] == "gpt-6.2-sol"
    assert summary["pages"]["daily-pack/pack-archived"]["incomplete"] is False
    rows = [json.loads(line) for line in (repo / "credits" / "daily" / "pack-archived.jsonl").read_text().splitlines()]
    writer_row = next(r for r in rows if r["role"] == "writer")
    assert writer_row["task"] == "missing-archived-task"
    assert writer_row["evidence"]["kind"] == "pr_comment"


def test_github_fetchers_use_shared_client_and_fail_closed_on_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: GitHub fetchers silently turn rate limits into object_unavailable or retain user logins."""
    from lu_machinery.credits import sync as credits_sync

    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append(list(args))
        endpoint = args[-1] if args[-1].startswith("repos/") else args[2]
        if "/comments" in endpoint:
            payload = json.dumps([
                {
                    "body": "### Cross-family review\nVERDICT: APPROVED",
                    "created_at": "2026-12-10T00:00:00Z",
                    "updated_at": "2026-12-10T00:00:00Z",
                    "author_association": "OWNER",
                    "html_url": "https://github.com/org/repo/pull/1#issuecomment-1",
                    "user": {"login": "should-never-be-kept"},
                },
                {
                    "body": "### Cross-family review\nVERDICT: APPROVED",
                    "created_at": "2026-12-10T00:00:00Z",
                    "updated_at": "2026-12-10T00:00:00Z",
                    "author_association": "NONE",
                    "html_url": "https://github.com/org/repo/pull/1#issuecomment-2",
                    "user": {"login": "stranger"},
                },
                {
                    "body": "### Cross-family review\nVERDICT: APPROVED",
                    "created_at": "2026-12-10T00:00:00Z",
                    "updated_at": "2026-12-10T00:05:00Z",
                    "author_association": "OWNER",
                    "html_url": "https://github.com/org/repo/pull/1#issuecomment-3",
                    "user": {"login": "edited-owner"},
                },
            ])
            return subprocess.CompletedProcess(args, 0, payload, "")
        if "missing.yaml" in endpoint:
            return subprocess.CompletedProcess(args, 1, b"", b'{"error":"github_http_error","status":404}')
        if "rate-limited.yaml" in endpoint:
            return subprocess.CompletedProcess(args, 75, b"", b'{"error":"github_rate_limited","reset_at":999}')
        if "/commits/deadbee" in endpoint:
            return subprocess.CompletedProcess(args, 1, "", '{"error":"github_http_error","status":422}')
        raise AssertionError(f"unexpected args: {args}")

    monkeypatch.setattr(credits_sync.github_client, "run", fake_run)

    comments = credits_sync._default_pr_comments_fetcher("org/repo", 1)
    assert comments == [
        {
            "body": "### Cross-family review\nVERDICT: APPROVED",
            "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/org/repo/pull/1#issuecomment-1",
        }
    ]
    assert "user" not in comments[0]
    assert credits_sync._default_github_blob_fetcher("org/repo", "abc1234", "missing.yaml") is None
    assert credits_sync._default_github_commit_sha_fetcher("org/repo", "deadbee") is None
    with pytest.raises(CreditsError) as exc_info:
        credits_sync._default_github_blob_fetcher("org/repo", "abc1234", "rate-limited.yaml")
    assert exc_info.value.code == "source_unavailable"
    assert len(calls) == 4


def _init_minimal_daily_repo(tmp_path: Path, *, name: str = "repo", extra_surfaces: list[dict[str, Any]] | None = None) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture Person Never Read")
    _git(repo, "config", "user.email", "person@example.invalid")
    surfaces: list[dict[str, Any]] = [
        {"surface": "daily-pack", "page_pattern": r"^src/data/daily/(?P<page>[^/]+)\.ts$", "record_dir": "credits/daily"},
    ]
    if extra_surfaces:
        surfaces.extend(extra_surfaces)
    (repo / "credits").mkdir()
    (repo / "credits" / "surfaces.v1.json").write_text(
        json.dumps({"schema": "credits_surfaces.v1", "credits_dir": "credits", "summary_file": "credits/summary.json", "surfaces": surfaces}),
        encoding="utf-8",
    )
    _git(repo, "add", "credits/surfaces.v1.json")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "chore: map")
    return repo


def test_sync_ignores_untrusted_edited_and_malformed_verdict_pr_comments(tmp_path: Path) -> None:
    """Defect class (F1): forged NONE-association, edited or bad-verdict PR comments forge credits or DoS sync."""
    repo = _init_minimal_daily_repo(tmp_path)
    pack = repo / "src" / "data" / "daily" / "forged.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const x = 1;\n")
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add forged (#601)")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    forged_comments = [
        {
            "created_at": "2026-12-09T10:00:00Z",
            "updated_at": "2026-12-09T10:00:00Z",
            "author_association": "NONE",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/601#issuecomment-6011",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol\n"
            ),
        },
        {
            "created_at": "2026-12-09T10:00:00Z",
            "updated_at": "2026-12-09T10:05:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/601#issuecomment-6012",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol\n"
            ),
        },
        {
            "created_at": "2026-12-09T10:00:00Z",
            "updated_at": "2026-12-09T10:00:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/601#issuecomment-6013",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                f"VERDICT: {'A' * 70}\n"
                "Reviewer model: claude-opus-5-5\n"
            ),
        },
    ]

    res = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        batch_state_dir=tmp_path / "state",
        pr_comments_fetcher=lambda _slug, _pr: forged_comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert res.rows_appended == 1
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["daily-pack/forged"]["writer"] is None
    assert summary["pages"]["daily-pack/forged"]["checkers"] == []
    assert summary["pages"]["daily-pack/forged"]["incomplete"] is True
    assert check_repo(repo).ok is True


def test_sync_only_page_and_interrupted_append_do_not_skip_other_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (F2): --only-page or an interrupted row write advances cursor and permanently skips other pages."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    task_root = state_dir / "tasks"
    _write_task(task_root, task_id="w-f2", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")

    (repo / "src" / "data" / "daily").mkdir(parents=True)
    (repo / "src" / "data" / "daily" / "one.ts").write_bytes(b"export const a = 1;\n")
    (repo / "src" / "data" / "daily" / "two.ts").write_bytes(b"export const b = 2;\n")
    _git(repo, "add", "src/data/daily/one.ts", "src/data/daily/two.ts")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add one and two (#602)\n\nX-Agent: codex/w-f2")

    # Case 1: --only-page followed by full sync must still credit page one.
    partial = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        only_page=("daily-pack", "two"),
        use_github=False,
    )
    assert partial.pages_updated == ("daily-pack/two",)
    full = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        use_github=False,
    )
    assert full.pages_updated == ("daily-pack/one",)
    assert check_repo(repo).ok is True

    # Case 2: simulated ENOSPC while writing the second row file must not lose it on retry.
    repo2 = _init_minimal_daily_repo(tmp_path, name="repo2")
    state2 = tmp_path / "state2"
    _write_task(state2 / "tasks", task_id="w-f2b", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")
    (repo2 / "src" / "data" / "daily").mkdir(parents=True)
    (repo2 / "src" / "data" / "daily" / "aaa.ts").write_bytes(b"export const a = 1;\n")
    (repo2 / "src" / "data" / "daily" / "bbb.ts").write_bytes(b"export const b = 2;\n")
    _git(repo2, "add", "src/data/daily/aaa.ts", "src/data/daily/bbb.ts")
    _git(repo2, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add aaa and bbb (#603)\n\nX-Agent: codex/w-f2b")

    real_replace = Path.write_text
    calls = {"n": 0}

    def fail_second_row(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self.name.endswith(".jsonl.tmp"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError(28, "No space left on device")
        return real_replace(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_second_row)
    with pytest.raises(OSError):
        sync_repo(repo2, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state2, use_github=False)
    monkeypatch.undo()

    retry = sync_repo(repo2, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state2, use_github=False)
    assert retry.pages_updated == ("daily-pack/bbb",)
    summary2 = json.loads((repo2 / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert sorted(summary2["pages"]) == ["daily-pack/aaa", "daily-pack/bbb"]
    assert check_repo(repo2).ok is True


def test_sync_archived_dispatch_idempotent_across_moving_head(tmp_path: Path) -> None:
    """Defect class (F3): archived_dispatch rows re-append whenever HEAD moves because commit/evidence used head_sha."""
    repo = _init_minimal_daily_repo(
        tmp_path,
        extra_surfaces=[
            {
                "surface": "a1-v1-lesson",
                "page_pattern": r"^site/a1-v1/(?P<page>[^/]+)\.mdx$",
                "record_dir": "credits/a1-v1",
                "archive_adapter": {"kind": "archived_dispatch", "path_template": "archive/{page}/dispatch"},
            }
        ],
    )
    page = repo / "site" / "a1-v1" / "greetings.mdx"
    page.parent.mkdir(parents=True)
    page.write_bytes(b"# Greetings\n")
    meta = repo / "archive" / "greetings" / "dispatch" / "01-write-meta.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"phase": "write", "agent": "codex (gpt-6.2-sol)", "ok": True, "finished_at": "2026-04-01T00:00:00Z"}), encoding="utf-8")
    _git(repo, "add", str(page.relative_to(repo)), str(meta.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "archive greetings")

    state_dir = tmp_path / "state"
    r1 = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r1.rows_appended == 1
    _git(repo, "add", "credits/")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "chore: commit credits 1")

    r2 = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r2.rows_appended == 0
    assert r2.summary_changed is False

    # Move HEAD again with an unrelated commit and sync from scratch (no watermark).
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "docs: readme")
    r3 = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=tmp_path / "fresh_state", use_github=False)
    assert r3.rows_appended == 0
    assert check_repo(repo).ok is True


def test_cli_sync_resolves_findings_db_manifest_pin_and_holds_watermark_when_missing(tmp_path: Path, capsys) -> None:
    """Defect class (F4): CLI sync never resolves findings_db manifest pins and permanently loses checkers."""
    repo = _init_minimal_daily_repo(
        tmp_path,
        extra_surfaces=[
            {
                "surface": "a1-lesson",
                "page_pattern": r"^site/a1/(?P<page>[^/]+/[0-9]+)\.mdx$",
                "record_dir": "credits/a1",
                "findings_level": "a1",
            }
        ],
    )
    lesson = repo / "site" / "a1" / "intro" / "1.mdx"
    lesson.parent.mkdir(parents=True)
    lesson_bytes = b"# Intro 1\n"
    lesson_sha = sha256_bytes(lesson_bytes)
    lesson.write_bytes(lesson_bytes)
    _git(repo, "add", str(lesson.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: intro lesson")

    state_dir = tmp_path / "batch_state"
    db_file = state_dir / "review-findings" / "a1.sqlite"
    manifest_path = tmp_path / "manifests" / "att-1.yaml"
    manifest_bytes = f"kind: lesson\ninputs:\n  lesson:\n    sha256: {lesson_sha}\n".encode()
    manifest_sha = sha256_bytes(manifest_bytes)
    task_root = state_dir / "tasks"
    task_root.mkdir(parents=True, exist_ok=True)
    (task_root / "a1-rev-cli.json").write_text(
        json.dumps({"task_id": "a1-rev-cli", "options": {"review_attempt": str(manifest_path)}}),
        encoding="utf-8",
    )

    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-cli",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "intro",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T12:00:00Z",
                    "task_id": "a1-rev-cli",
                },
            )
    finally:
        conn.close()

    # Run 1 through CLI main(): manifest missing -> manifest_unavailable and watermark stays at 0.
    rc1 = credits_cli_main(["sync", "--repo", "public", "--repo-root", str(repo), "--batch-state", str(state_dir), "--no-github"])
    assert rc1 == 0
    capsys.readouterr()
    rows1 = [json.loads(line) for line in (repo / "credits" / "a1" / "intro" / "1.jsonl").read_text().splitlines()]
    ver1 = [r for r in rows1 if r["role"] == "verifier"]
    assert len(ver1) == 1 and ver1[0]["checked_unknown_reason"] == "manifest_unavailable"
    wm1 = json.loads((state_dir / "credits" / "public.watermarks.json").read_text(encoding="utf-8"))
    assert wm1["findings_db/a1"] == 0

    # Run 2 while manifest is STILL missing -> must stay idempotent (0 rows appended).
    rc2 = credits_cli_main(["sync", "--repo", "public", "--repo-root", str(repo), "--batch-state", str(state_dir), "--no-github"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["rows_appended"] == 0

    # Now restore the manifest file on disk; Run 3 through CLI main() resolves inputs.lesson.sha256 and advances watermark!
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes(manifest_bytes)
    rc3 = credits_cli_main(["sync", "--repo", "public", "--repo-root", str(repo), "--batch-state", str(state_dir), "--no-github"])
    assert rc3 == 0
    capsys.readouterr()
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["a1-lesson/intro/1"]["checkers"] == ["claude-opus-5-5"]
    wm3 = json.loads((state_dir / "credits" / "public.watermarks.json").read_text(encoding="utf-8"))
    assert wm3["findings_db/a1"] == 1
    assert check_repo(repo).ok is True


def test_sync_backfill_over_deleted_and_renamed_pages_passes_check(tmp_path: Path) -> None:
    """Defect class (F5): backfill writes orphaned row files for deleted/renamed pages and loses renamed page's writer."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    _write_task(state_dir / "tasks", task_id="w-f5", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")
    _write_task(state_dir / "tasks", task_id="r-f5", agent="claude", model="claude-opus-5-5", repository="kube-dojo/kube-dojo.github.io")

    daily = repo / "src" / "data" / "daily"
    daily.mkdir(parents=True)
    for stem in ("one", "old", "ren"):
        (daily / f"{stem}.ts").write_bytes(f"export const {stem} = 1;\n".encode())
    _git(repo, "add", "src/data/daily/")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add one, old, ren (#605)\n\nX-Agent: codex/w-f5")

    _git(repo, "rm", "-q", "src/data/daily/old.ts")
    _git(repo, "mv", "src/data/daily/ren.ts", "src/data/daily/new.ts")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "refactor: drop old and rename ren (#606)\n\nX-Agent: claude/r-f5")

    sync_repo(repo, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state_dir, use_github=False)
    assert not (repo / "credits" / "daily" / "old.jsonl").exists()
    assert not (repo / "credits" / "daily" / "ren.jsonl").exists()
    assert (repo / "credits" / "daily" / "new.jsonl").is_file()

    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert sorted(summary["pages"]) == ["daily-pack/new", "daily-pack/one"]
    assert summary["pages"]["daily-pack/new"]["writer"] == "gpt-6.2-sol"
    assert summary["pages"]["daily-pack/new"]["revisers"] == ["claude-opus-5-5"]
    chk = check_repo(repo)
    assert chk.ok is True, chk.errors


def test_publication_of_normalizes_context_suffixed_author_model_and_never_drops_verdict() -> None:
    """Defect class (F6): context-suffixed author model like claude-opus-5-5[1m] causes publication_of to return None."""
    head_sha = "b" * 40
    body = record_cf_verdict.build_comment(
        sha=head_sha,
        task_id="rv-ctx-1",
        started="2026-12-09T10:00:00.000000+00:00",
        verdict="CHANGES_REQUESTED",
        model="gpt-6.2-sol",
        family="openai",
        reply="needs fix",
        author_models=("claude-opus-5-5[1m]",),
        effort="high",
    )
    comment = {"created_at": "2026-12-09T10:05:00Z", "body": body}
    entry, reason = record_cf_verdict.publication_of("agentic-machinery/machinery", 999, comment)
    assert entry is not None, reason
    assert entry["author_models"] == ["claude-opus-5-5"]
    assert entry["reviewer_model"] == "gpt-6.2-sol"

    # Unnormalizable author token must omit author_models rather than dropping the publication entry!
    bad_body = record_cf_verdict.build_comment(
        sha=head_sha,
        task_id="rv-ctx-2",
        started="2026-12-09T10:00:00.000000+00:00",
        verdict="CHANGES_REQUESTED",
        model="gpt-6.2-sol",
        family="openai",
        reply="needs fix",
        author_models=("custom-model[200k]",),
        effort="high",
    )
    bad_comment = {"created_at": "2026-12-09T10:05:00Z", "body": bad_body}
    entry2, reason2 = record_cf_verdict.publication_of("agentic-machinery/machinery", 999, bad_comment)
    assert entry2 is not None, reason2
    assert "author_models" not in entry2


def test_sync_squash_commit_with_repeated_same_author_trailer_preserves_writer(tmp_path: Path) -> None:
    """Defect class (F7): squash commit repeating the same X-Agent trailer falsely triggers ambiguous_record."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    _write_task(state_dir / "tasks", task_id="w-sq", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")

    pack = repo / "src" / "data" / "daily" / "squashed.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const sq = 1;\n")
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "feat: squashed (#607)\n\n* commit 1\nX-Agent: codex/w-sq\n\n* commit 2\nX-Agent: codex/w-sq",
    )

    sync_repo(repo, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state_dir, use_github=False)
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["daily-pack/squashed"]["writer"] == "gpt-6.2-sol"
    assert summary["pages"]["daily-pack/squashed"]["incomplete"] is False


def test_sync_late_publication_import_resolves_checked_sha256_at_pr_head(tmp_path: Path) -> None:
    """Defect class (F9): late publications.jsonl import leaves checked_sha256 null when PR head differs from squash SHA."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    _write_task(state_dir / "tasks", task_id="w-f9", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")

    pack = repo / "src" / "data" / "daily" / "late.ts"
    pack.parent.mkdir(parents=True)
    pack_bytes = b"export const late = 1;\n"
    pack.write_bytes(pack_bytes)
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add late (#609)\n\nX-Agent: codex/w-f9")

    # Initial sync before publication exists.
    sync_repo(repo, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state_dir, use_github=False)

    # Late publication recorded with the PR head SHA (distinct from squash commit SHA).
    pr_head = "f" * 40
    model_stats_rows.record_publications(
        state_dir,
        [
            model_stats_rows.publication(
                task_id="rv-late-1",
                repository="kube-dojo/kube-dojo.github.io",
                pr=609,
                head=pr_head,
                verdict="APPROVED",
                published_at="2026-12-09T14:00:00Z",
                reviewer_model="claude-opus-5-5",
                reviewer_family="anthropic",
                author_models=["gpt-6.2-sol"],
            )
        ],
    )

    res = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        pr_comments_fetcher=lambda _slug, _pr: [],
        github_blob_fetcher=lambda _slug, ref, _rel: pack_bytes if ref == pr_head else None,
    )
    assert res.rows_appended == 1
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["daily-pack/late"]["checkers"] == ["claude-opus-5-5"]
    assert check_repo(repo).ok is True


def test_sync_discarded_worktree_and_no_github_do_not_skip_history_in_fresh_checkout(tmp_path: Path) -> None:
    """Defect class (F10): host-local watermarks advance on uncommitted or --no-github output so another worktree loses rows."""
    import shutil

    repo = _init_minimal_daily_repo(
        tmp_path,
        extra_surfaces=[
            {
                "surface": "a1-lesson",
                "page_pattern": r"^site/a1/(?P<page>[^/]+/[0-9]+)\.mdx$",
                "record_dir": "credits/a1",
                "findings_level": "a1",
            }
        ],
    )
    state_dir = tmp_path / "shared_state"
    _write_task(state_dir / "tasks", task_id="w-f10", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")

    pack = repo / "src" / "data" / "daily" / "pack-a.ts"
    pack.parent.mkdir(parents=True)
    pack_bytes = b"export const a = 1;\n"
    pack.write_bytes(pack_bytes)
    lesson = repo / "site" / "a1" / "greet" / "1.mdx"
    lesson.parent.mkdir(parents=True)
    lesson_bytes = b"# Greet\n"
    lesson.write_bytes(lesson_bytes)
    _git(repo, "add", str(pack.relative_to(repo)), str(lesson.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add pack-a and greet (#610)\n\nX-Agent: codex/w-f10")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    # Seed findings_db + manifest for greet/1 so off-Git watermarks are also exercised across discarded worktree.
    manifest_bytes = f"kind: lesson\ninputs:\n  lesson:\n    sha256: {sha256_bytes(lesson_bytes)}\n".encode()
    manifest_sha = sha256_bytes(manifest_bytes)
    mfile = state_dir / "review-receipts" / "rev-f10" / "manifest.yaml"
    mfile.parent.mkdir(parents=True, exist_ok=True)
    mfile.write_bytes(manifest_bytes)
    conn = findings_db.connect(state_dir / "review-findings" / "a1.sqlite")
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-f10",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "greet",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T15:00:00Z",
                    "task_id": "a1-f10-1",
                },
            )
    finally:
        conn.close()

    # Case 1: Sync into disposable worktree copy 1 (--no-github), then discard copy 1.
    wt1 = tmp_path / "wt1"
    shutil.copytree(repo, wt1)
    r_wt1 = sync_repo(wt1, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state_dir, use_github=False)
    assert r_wt1.rows_appended == 3
    shutil.rmtree(wt1)

    # Syncing the clean original checkout with the SAME shared state_dir must still derive all rows!
    r_orig = sync_repo(repo, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state_dir, use_github=False)
    assert r_orig.rows_appended == 3
    summary1 = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary1["pages"]["daily-pack/pack-a"]["writer"] == "gpt-6.2-sol"
    assert summary1["pages"]["a1-lesson/greet/1"]["checkers"] == ["claude-opus-5-5"]

    # Case 2: Following --no-github sync with an online sync (GitHub enabled) must still pick up PR comment reviewers!
    comments = [
        {
            "created_at": "2026-12-09T15:10:00Z",
            "updated_at": "2026-12-09T15:10:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/610#issuecomment-6101",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol\n"
                "Task id: rv-610-1\n"
            ),
        }
    ]
    r_online = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert r_online.rows_appended == 2  # reviewer row for pack-a and greet/1 from PR #610
    summary2 = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary2["pages"]["daily-pack/pack-a"]["checkers"] == ["claude-opus-5-5"]
    assert check_repo(repo).ok is True


def test_sync_rewalk_after_expired_task_or_ledger_shift_preserves_writer_and_avoids_duplicate_reviewer(tmp_path: Path) -> None:
    """Defect class (F11): re-walking history after task expiry or evidence source shift appends duplicate/null rows and erases writer."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    task_root = state_dir / "tasks"
    _write_task(task_root, task_id="w-f11", agent="codex", model="gpt-6.2-sol", repository="kube-dojo/kube-dojo.github.io")

    pack = repo / "src" / "data" / "daily" / "one.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const one = 1;\n")
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add one (#611)\n\nX-Agent: codex/w-f11")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    comments = [
        {
            "created_at": "2026-12-09T16:00:00Z",
            "updated_at": "2026-12-09T16:00:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/611#issuecomment-6111",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol\n"
                "Task id: rv-611-1\n"
            ),
        }
    ]
    r1 = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert r1.rows_appended == 2
    _git(repo, "add", "credits/")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "chore: commit credits")

    # Expire the author task record AND record the same review in publications.jsonl (evidence shifts pr_comment -> verdict).
    (task_root / "w-f11.json").unlink()
    model_stats_rows.record_publications(
        state_dir,
        [
            model_stats_rows.publication(
                task_id="rv-611-1",
                repository="kube-dojo/kube-dojo.github.io",
                pr=611,
                head=commit_sha,
                verdict="APPROVED",
                published_at="2026-12-09T16:00:00Z",
                reviewer_model="claude-opus-5-5",
                reviewer_family="anthropic",
                author_models=["gpt-6.2-sol"],
            )
        ],
    )

    # Probe 1: --only-page re-walk must append 0 rows and preserve writer & single reviewer.
    r_only = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        only_page=("daily-pack", "one"),
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert r_only.rows_appended == 0

    # Probe 2: full sync with a fresh empty state directory (no tasks, no watermarks) must append 0 rows and preserve writer!
    r_fresh = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=tmp_path / "fresh_state",
        use_github=False,
    )
    assert r_fresh.rows_appended == 0
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["daily-pack/one"]["writer"] == "gpt-6.2-sol"
    assert summary["pages"]["daily-pack/one"]["checkers"] == ["claude-opus-5-5"]
    assert summary["pages"]["daily-pack/one"]["incomplete"] is False
    assert check_repo(repo).ok is True


def test_sync_findings_db_holds_watermark_for_pre_merge_lesson_and_advances_for_deleted_lesson(tmp_path: Path) -> None:
    """Defect class (F12): findings_db watermark skips pre-merge lesson reviews recorded before the lesson lands in Git."""
    repo = _init_minimal_daily_repo(
        tmp_path,
        extra_surfaces=[
            {
                "surface": "a1-lesson",
                "page_pattern": r"^site/a1/(?P<page>[^/]+/[0-9]+)\.mdx$",
                "record_dir": "credits/a1",
                "findings_level": "a1",
            }
        ],
    )
    state_dir = tmp_path / "state"

    # Add and delete an old lesson so Git history proves it once existed and was deleted.
    gone = repo / "site" / "a1" / "removed" / "1.mdx"
    gone.parent.mkdir(parents=True)
    gone.write_bytes(b"# Removed\n")
    _git(repo, "add", str(gone.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add removed")
    _git(repo, "rm", "-q", str(gone.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "chore: delete removed")

    # Seed attempt 1 for the deleted lesson AND attempt 2 for an upcoming pre-merge lesson not yet in Git.
    future_bytes = b"# Upcoming lesson\n"
    future_manifest = f"kind: lesson\ninputs:\n  lesson:\n    sha256: {sha256_bytes(future_bytes)}\n".encode()
    future_manifest_sha = sha256_bytes(future_manifest)
    mfile = state_dir / "review-receipts" / "rev-future" / "manifest.yaml"
    mfile.parent.mkdir(parents=True, exist_ok=True)
    mfile.write_bytes(future_manifest)

    db_file = state_dir / "review-findings" / "a1.sqlite"
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-gone",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "removed",
                    "lesson_n": 1,
                    "manifest_sha256": "a" * 64,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T10:00:00Z",
                    "task_id": "a1-gone-1",
                },
            )
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-future",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "upcoming",
                    "lesson_n": 1,
                    "manifest_sha256": future_manifest_sha,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T11:00:00Z",
                    "task_id": "a1-future-1",
                },
            )
    finally:
        conn.close()

    # Sync before upcoming/1 lands: advances past deleted removed/1 (seq 1) but holds BEFORE upcoming/1 (seq 2)!
    r_before = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r_before.rows_appended == 0
    wm_before = json.loads((state_dir / "credits" / "public.watermarks.json").read_text(encoding="utf-8"))
    assert wm_before["findings_db/a1"] == 1
    assert check_repo(repo).ok is True

    # Now upcoming/1 lands with the exact reviewed bytes; next sync must credit claude-opus-5-5 and advance watermark to 2!
    upcoming = repo / "site" / "a1" / "upcoming" / "1.mdx"
    upcoming.parent.mkdir(parents=True)
    upcoming.write_bytes(future_bytes)
    _git(repo, "add", str(upcoming.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: land upcoming lesson")

    r_after = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r_after.rows_appended == 2  # writer(not_recorded) + verifier(claude-opus-5-5)
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["a1-lesson/upcoming/1"]["checkers"] == ["claude-opus-5-5"]
    wm_after = json.loads((state_dir / "credits" / "public.watermarks.json").read_text(encoding="utf-8"))
    assert wm_after["findings_db/a1"] == 2
    assert check_repo(repo).ok is True


def test_sync_publications_ledger_author_fallback_does_not_crash_or_merge_comments(tmp_path: Path) -> None:
    """Defect class (F13): ledger-supplied author_models triggers UnboundLocalError or merges PR-comment authors."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    pack = repo / "src" / "data" / "daily" / "ledger-author.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const x = 1;\n")
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add ledger-author (#613)")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    model_stats_rows.record_publications(
        state_dir,
        [
            model_stats_rows.publication(
                task_id="rv-613-1",
                repository="kube-dojo/kube-dojo.github.io",
                pr=613,
                head=commit_sha,
                verdict="APPROVED",
                published_at="2026-12-09T17:00:00Z",
                reviewer_model="claude-opus-5-5",
                reviewer_family="anthropic",
                author_models=["gpt-6.2-sol"],
            )
        ],
    )

    # First exercise CLI --no-github --only-page (the exact F13 reproducer).
    rc = credits_cli_main([
        "sync",
        "--repo",
        "kube-dojo",
        "--repo-root",
        str(repo),
        "--batch-state",
        str(state_dir),
        "--no-github",
        "--only-page",
        "daily-pack/ledger-author",
    ])
    assert rc == 0
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["daily-pack/ledger-author"]["writer"] == "gpt-6.2-sol"
    assert summary["pages"]["daily-pack/ledger-author"]["checkers"] == ["claude-opus-5-5"]
    assert summary["pages"]["daily-pack/ledger-author"]["incomplete"] is False

    # Second: verify online sync does NOT merge conflicting comment authors when ledger already supplied author_models.
    repo2 = _init_minimal_daily_repo(tmp_path, name="repo_f13_online")
    p2 = repo2 / "src" / "data" / "daily" / "ledger-author.ts"
    p2.parent.mkdir(parents=True)
    p2.write_bytes(b"export const x = 1;\n")
    _git(repo2, "add", str(p2.relative_to(repo2)))
    _git(repo2, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add ledger-author (#613)")
    c2 = _git(repo2, "rev-parse", "HEAD")
    state2 = tmp_path / "state2"
    model_stats_rows.record_publications(
        state2,
        [
            model_stats_rows.publication(
                task_id="rv-613-2",
                repository="kube-dojo/kube-dojo.github.io",
                pr=613,
                head=c2,
                verdict="APPROVED",
                published_at="2026-12-09T17:00:00Z",
                reviewer_model="claude-opus-5-5",
                reviewer_family="anthropic",
                author_models=["gpt-6.2-sol"],
            )
        ],
    )
    comments = [
        {
            "created_at": "2026-12-09T17:01:00Z",
            "updated_at": "2026-12-09T17:01:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/613#issuecomment-6131",
            "body": (
                "### Cross-family review\n"
                f"head: {c2}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol, claude-sonnet-5-5\n"
                "Task id: rv-613-2\n"
            ),
        }
    ]
    sync_repo(
        repo2,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state2,
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    summary2 = json.loads((repo2 / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary2["pages"]["daily-pack/ledger-author"]["writer"] == "gpt-6.2-sol"
    assert summary2["pages"]["daily-pack/ledger-author"]["incomplete"] is False


def test_sync_discarded_worktree_unchanged_summary_and_since_do_not_skip_off_git_rows(tmp_path: Path) -> None:
    """Defect class (F10): unchanged-summary second review or --since run in discarded worktree skips off-Git rows in main checkout."""
    import shutil

    repo = _init_minimal_daily_repo(
        tmp_path,
        extra_surfaces=[
            {
                "surface": "a1-lesson",
                "page_pattern": r"^site/a1/(?P<page>[^/]+/[0-9]+)\.mdx$",
                "record_dir": "credits/a1",
                "findings_level": "a1",
            }
        ],
    )
    state_dir = tmp_path / "shared_state"
    lesson = repo / "site" / "a1" / "intro" / "1.mdx"
    lesson.parent.mkdir(parents=True)
    lesson_bytes = b"# Intro\n"
    lesson.write_bytes(lesson_bytes)
    _git(repo, "add", str(lesson.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: intro")
    head_sha = _git(repo, "rev-parse", "HEAD")

    manifest_bytes = f"kind: lesson\ninputs:\n  lesson:\n    sha256: {sha256_bytes(lesson_bytes)}\n".encode()
    manifest_sha = sha256_bytes(manifest_bytes)
    for rev_id in ("rev-a", "rev-b", "rev-c"):
        mfile = state_dir / "review-receipts" / rev_id / "manifest.yaml"
        mfile.parent.mkdir(parents=True, exist_ok=True)
        mfile.write_bytes(manifest_bytes)

    db_file = state_dir / "review-findings" / "a1.sqlite"
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-a",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "intro",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T10:00:00Z",
                    "task_id": "a1-rev-a",
                },
            )
    finally:
        conn.close()

    # Initial committed sync on repo (records rev-a).
    sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)

    # Case 1: Second approving review by the SAME model leaves summary.json identical, synced in disposable wt1 then discarded.
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-b",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "intro",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "claude-opus-5-5",
                    "reviewer_family": "anthropic",
                    "harness": "claude",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T11:00:00Z",
                    "task_id": "a1-rev-b",
                },
            )
    finally:
        conn.close()

    wt1 = tmp_path / "wt1"
    shutil.copytree(repo, wt1)
    r_wt1 = sync_repo(wt1, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r_wt1.rows_appended == 1 and r_wt1.summary_changed is False
    shutil.rmtree(wt1)

    # Original checkout MUST still append rev-b because its rows_sha256 does not match wt1's!
    r_orig = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r_orig.rows_appended == 1

    # Case 2: --since HEAD run in disposable wt2 for rev-c must NOT advance shared watermark on repo!
    conn = findings_db.connect(db_file)
    try:
        with findings_db.transaction(conn):
            findings_db.insert_attempt(
                conn,
                {
                    "review_id": "rev-c",
                    "attempt_id": "att-1",
                    "kind": "lesson",
                    "level": "a1",
                    "slug": "intro",
                    "lesson_n": 1,
                    "manifest_sha256": manifest_sha,
                    "reviewer_model": "gemini-4-neon-high",
                    "reviewer_family": "google",
                    "harness": "agy",
                    "verdict": "APPROVE",
                    "validated_at": "2026-12-09T12:00:00Z",
                    "task_id": "a1-rev-c",
                },
            )
    finally:
        conn.close()

    wt2 = tmp_path / "wt2"
    shutil.copytree(repo, wt2)
    r_wt2 = sync_repo(
        wt2,
        repo_slug="learn-ukrainian/learn-ukrainian.github.io",
        repo_key="public",
        since_commit=head_sha,
        batch_state_dir=state_dir,
        use_github=False,
    )
    assert r_wt2.rows_appended == 1
    shutil.rmtree(wt2)

    r_orig2 = sync_repo(repo, repo_slug="learn-ukrainian/learn-ukrainian.github.io", repo_key="public", batch_state_dir=state_dir, use_github=False)
    assert r_orig2.rows_appended == 1
    summary = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert summary["pages"]["a1-lesson/intro/1"]["checkers"] == ["claude-opus-5-5", "gemini-4-neon"]
    assert check_repo(repo).ok is True


def test_sync_offline_then_online_upgrades_not_recorded_writer_in_summary(tmp_path: Path) -> None:
    """Defect class (F14): page first synced with --no-github keeps writer null after a later online sync resolves it."""
    repo = _init_minimal_daily_repo(tmp_path)
    state_dir = tmp_path / "state"
    pack = repo / "src" / "data" / "daily" / "offline-first.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const x = 1;\n")
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add offline-first (#614)")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    r_off = sync_repo(repo, repo_slug="kube-dojo/kube-dojo.github.io", repo_key="kube-dojo", batch_state_dir=state_dir, use_github=False)
    assert r_off.rows_appended == 1
    s_off = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert s_off["pages"]["daily-pack/offline-first"]["writer"] is None
    assert s_off["pages"]["daily-pack/offline-first"]["incomplete"] is True

    comments = [
        {
            "created_at": "2026-12-09T18:00:00Z",
            "updated_at": "2026-12-09T18:00:00Z",
            "author_association": "OWNER",
            "html_url": "https://github.com/kube-dojo/kube-dojo.github.io/pull/614#issuecomment-6141",
            "body": (
                "### Cross-family review\n"
                f"head: {commit_sha}\n"
                "VERDICT: APPROVED\n"
                "Reviewer model: claude-opus-5-5\n"
                "Authored by: gpt-6.2-sol\n"
                "Task id: rv-614-1\n"
            ),
        }
    ]
    r_on = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert r_on.rows_appended == 2
    s_on = json.loads((repo / "credits" / "summary.json").read_text(encoding="utf-8"))
    assert s_on["pages"]["daily-pack/offline-first"]["writer"] == "gpt-6.2-sol"
    assert s_on["pages"]["daily-pack/offline-first"]["checkers"] == ["claude-opus-5-5"]
    assert s_on["pages"]["daily-pack/offline-first"]["incomplete"] is False

    # Third sync must be a complete no-op.
    r_third = sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=state_dir,
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    assert r_third.rows_appended == 0
    assert check_repo(repo).ok is True


def test_sync_credits_a_carried_approval_as_the_one_review_it_repeats(tmp_path: Path) -> None:
    """Defect class: an approval carried over a clean update adds a second reviewer row for the same review (#3319)."""
    repo = _init_minimal_daily_repo(tmp_path)
    pack = repo / "src" / "data" / "daily" / "one.ts"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"export const one = 1;\n")
    _git(repo, "add", str(pack.relative_to(repo)))
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: add one (#612)\n\nX-Agent: codex/w-carry")
    reviewed = _git(repo, "rev-parse", "HEAD")

    def comment(number: int, sha: str, carried_from: str | None = None) -> dict[str, object]:
        posted = f"2026-12-09T16:0{number}:00Z"
        return {
            "created_at": posted,
            "updated_at": posted,
            "author_association": "OWNER",
            "html_url": f"https://github.com/kube-dojo/kube-dojo.github.io/pull/612#issuecomment-612{number}",
            "body": record_cf_verdict.build_comment(
                sha=sha, task_id="rv-612-1", started="2026-12-09T15:50:00.000000+00:00", verdict="APPROVED",
                model="claude-opus-5-5", family="anthropic", reply="VERDICT: APPROVE",
                author_models=["gpt-6.2-sol"], carried_from=carried_from,
            ),
        }

    comments = [comment(1, reviewed), comment(2, "b" * 40, carried_from=reviewed)]
    sync_repo(
        repo,
        repo_slug="kube-dojo/kube-dojo.github.io",
        repo_key="kube-dojo",
        batch_state_dir=tmp_path / "state",
        pr_comments_fetcher=lambda _slug, _pr: comments,
        github_blob_fetcher=lambda *_args: None,
    )
    rows = [
        json.loads(line)
        for path in (repo / "credits").rglob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert [(row["checked_head"], row["round"]) for row in rows if row["role"] == "reviewer"] == [(reviewed, 1)]
