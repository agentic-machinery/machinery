"""Tests for cli release watch (--baseline), kubedojo curriculum feed, and daily drift check."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.control_plane import news_store
from lu_machinery.intake import cli_watch, drift, kubedojo


def test_cli_watch_daily_and_baseline_event_keys_for_all_tracked_clis() -> None:
    """Defect class: missing CLI release feed (agy/claude/codex/t3code) or non-deterministic baseline event_key format."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def fake_fetch(url: str, _headers: Any, _timeout: float, _max_bytes: int) -> bytes:
        if "manifests/linux_amd64.json" in url:
            return json.dumps(
                {
                    "version": "1.5.0",
                    "published_at": "2026-12-18T10:00:00Z",
                    "release_notes": "Added background task improvements.",
                }
            ).encode("utf-8")
        if "anthropics/claude-code" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v2.2.0",
                        "html_url": "https://github.com/anthropics/claude-code/releases/tag/v2.2.0",
                        "published_at": "2026-12-18T12:00:00Z",
                        "body": "Security hardening for sandbox permissions.",
                    },
                    {
                        "tag_name": "v2.1.330",
                        "html_url": "https://github.com/anthropics/claude-code/releases/tag/v2.1.330",
                        "published_at": "2026-11-10T12:00:00Z",
                        "body": "Added structured hooks flag.",
                    },
                ]
            ).encode("utf-8")
        if "openai/codex" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "rust-v0.50.0",
                        "html_url": "https://github.com/openai/codex/releases/tag/rust-v0.50.0",
                        "published_at": "2026-12-17T08:00:00Z",
                        "body": "Improved workspace-write sandbox.",
                    }
                ]
            ).encode("utf-8")
        if "pingdotgg/t3code" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v0.9.4",
                        "html_url": "https://github.com/pingdotgg/t3code/releases/tag/v0.9.4",
                        "published_at": "2026-12-16T08:00:00Z",
                        "body": "Added multi-session pane.",
                    }
                ]
            ).encode("utf-8")
        raise AssertionError(f"Unexpected URL: {url}")

    installed = {"agy": "1.4.2", "claude": "2.1.320", "codex": "0.49.0", "t3code": "0.9.0"}

    daily = cli_watch.collect_cli_releases(fetcher=fake_fetch, installed_versions=installed, baseline=False, now=now)
    assert daily.status == "ok"
    daily_keys = {i.event_key for i in daily.items}
    assert {"cli:agy:1.5.0", "cli:claude:2.2.0", "cli:codex:0.50.0", "cli:t3code:0.9.4"} <= daily_keys

    base = cli_watch.collect_cli_releases(fetcher=fake_fetch, installed_versions=installed, baseline=True, now=now)
    assert base.status == "ok"
    base_keys = {i.event_key for i in base.items}
    assert base_keys == {
        "cli-baseline:agy:1.5.0",
        "cli-baseline:claude:2.2.0",
        "cli-baseline:codex:0.50.0",
        "cli-baseline:t3code:0.9.4",
    }
    claude_base = next(i for i in base.items if i.event_key == "cli-baseline:claude:2.2.0")
    assert "90-day" in claude_base.summary
    assert "2.1.330" in claude_base.summary


def test_kubedojo_collector_discovers_repo_projects_and_emits_valid_news_projects(tmp_path: Path) -> None:
    """Defect class: KubeDojo releases fail news_store project validation or miss K8s/CKA curriculum updates."""
    kd_repo = tmp_path / "kube-dojo"
    docs_dir = kd_repo / "src" / "content" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "radar.md").write_text("# Release Radar\nCovers Kubernetes 1.37, Cilium, and Helm.\n", encoding="utf-8")

    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def fake_fetch(url: str, _headers: Any, _timeout: float, _max_bytes: int) -> bytes:
        if "kubernetes/kubernetes" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v1.38.0",
                        "html_url": "https://github.com/kubernetes/kubernetes/releases/tag/v1.38.0",
                        "published_at": "2026-12-15T00:00:00Z",
                        "body": "Kubernetes 1.38 GA with Ingress v1beta1 removal.",
                    }
                ]
            ).encode("utf-8")
        if "cncf/curriculum" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v2026.12",
                        "html_url": "https://github.com/cncf/curriculum/releases/tag/v2026.12",
                        "published_at": "2026-12-18T00:00:00Z",
                        "body": "CKA and CKS exam version updated to Kubernetes 1.38.",
                    }
                ]
            ).encode("utf-8")
        if "cilium/cilium" in url:
            return json.dumps(
                [
                    {
                        "tag_name": "v1.18.1",
                        "html_url": "https://github.com/cilium/cilium/releases/tag/v1.18.1",
                        "published_at": "2026-12-17T00:00:00Z",
                        "body": "Patch release.",
                    }
                ]
            ).encode("utf-8")
        return b"[]"

    res = kubedojo.collect_kubedojo(fetcher=fake_fetch, kubedojo_repo=kd_repo, now=now)
    assert res.status == "ok"
    assert "cilium" in res.metadata["watched_slugs"]
    assert "helm" in res.metadata["watched_slugs"]
    by_key = {i.event_key: i for i in res.items}
    assert "kubedojo:kubernetes:1.38.0" in by_key
    assert "kubedojo:cncf-curriculum:2026.12" in by_key
    for item in res.items:
        assert item.topic == "kubedojo"
        # Must pass real news_store.validate_projects (installed fleet_repos.yaml key).
        assert news_store.validate_projects(item.projects) == ["kube-dojo"]


def test_drift_collector_honors_a1_held_prs_and_surfaces_monitor_journal_and_repo_drift() -> None:
    """Defect class: A1 held PRs (#13700/#13688/#13693/#13696) falsely trigger stale-PR drift or real drift is missed."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    orient_payload = {
        "alerts": [{"name": "runner-disk-high"}],
        "release": {"behind_main": True, "installed": "0.1.139", "main_head": "765a9e59148f"},
        "git_hygiene": {"residue_count": 2},
    }
    journal_entries = [
        {"id": "j-1", "alias": "stale-worker", "status": "blocked"},
        {"id": "j-2", "alias": "ok-item", "status": "closed"},
    ]

    def fake_gh(args: Any) -> Any:
        if args[:2] == ["pr", "list"] and "--state" in args and "open" in args:
            return [
                # All four A1 held PRs are old (>10d) and MUST be ignored.
                {"number": 13700, "title": "A1 hold 1", "updatedAt": "2026-12-01T00:00:00Z"},
                {"number": 13688, "title": "A1 hold 2", "updatedAt": "2026-12-01T00:00:00Z"},
                {"number": 13693, "title": "A1 hold 3", "updatedAt": "2026-12-01T00:00:00Z"},
                {"number": 13696, "title": "A1 hold 4", "updatedAt": "2026-12-01T00:00:00Z"},
                # One non-held stale PR MUST be reported.
                {"number": 9999, "title": "Unheld stale PR", "updatedAt": "2026-12-10T00:00:00Z"},
            ]
        if args[:2] == ["pr", "list"] and "merged" in args:
            return [{"number": 3018, "title": "Merged today", "mergedAt": "2026-12-19T05:00:00Z"}]
        if args[0] == "api" and "milestones" in args[1]:
            return [{"title": "M-December", "due_on": "2026-12-15T00:00:00Z", "open_issues": 3}]
        return []

    res = drift.collect_drift(
        monitor_reader=lambda: orient_payload,
        journal_reader=lambda _since: journal_entries,
        gh_runner=fake_gh,
        tracked_repos=(("public", "learn-ukrainian/learn-ukrainian.github.io"),),
        now=now,
    )
    assert res.status == "ok"
    keys = {i.event_key for i in res.items}
    assert {
        "drift:20261219:monitor-open-alerts",
        "drift:20261219:release-behind-main",
        "drift:20261219:public-git-hygiene",
        "drift:20261219:journal-blocked",
        "drift:20261219:stale-prs-public",
        "drift:20261219:overdue-milestone-public",
    } <= keys
    stale_item = next(i for i in res.items if i.event_key == "drift:20261219:stale-prs-public")
    assert "#9999" in stale_item.summary
    for held in ("13700", "13688", "13693", "13696"):
        assert held not in stale_item.summary
    assert len(res.metadata["held_prs_ignored"]) == 4
    assert all(i.topic == "servers" for i in res.items)
