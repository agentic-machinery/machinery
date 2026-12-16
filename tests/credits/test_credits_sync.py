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

    # Seed fixture A1 findings DB.
    db_file = batch_state / "review-findings" / "a1.sqlite"
    manifest_sha = "d" * 64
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
        manifest_pins={manifest_sha: a1_sha},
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
        manifest_pins={manifest_sha: a1_sha},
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
        manifest_pins={manifest_sha: a1_sha},
        use_github=False,
    )
    assert third.commits_walked == 0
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
    assert entry["author_models"] == ["gemini-4-neon-high", "gpt-6.2-sol"]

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
                    "html_url": "https://github.com/org/repo/pull/1#issuecomment-1",
                    "user": {"login": "should-never-be-kept"},
                }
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
