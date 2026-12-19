"""Tests for cli release watch (--baseline), kubedojo curriculum feed, and daily drift check."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.control_plane import news_store
from lu_machinery.intake import cli_watch, drift, kubedojo
from lu_machinery.intake.http_safe import UnsafeFetchError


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

    # F6: GitHub releases URLs must cap per_page=10 so large release notes (e.g. openai/codex) stay under 2 MiB.
    assert "per_page=10" in cli_watch.CLAUDE_RELEASES_URL
    assert "per_page=10" in cli_watch.CODEX_RELEASES_URL
    assert "per_page=10" in cli_watch.T3CODE_RELEASES_URL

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


def test_kubedojo_handles_repo_without_releases_via_commits_fallback() -> None:
    """Defect class: repos with no GitHub Releases (e.g. cncf/curriculum returning [] or 404) crash or drop updates (F6)."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def fake_fetch(url: str, _headers: Any, _timeout: float, _max_bytes: int) -> bytes:
        if "cncf/curriculum/releases" in url:
            raise UnsafeFetchError("http_404")
        if "cncf/curriculum/commits" in url:
            return json.dumps(
                [
                    {
                        "sha": "abcdef1234567890",
                        "html_url": "https://github.com/cncf/curriculum/commit/abcdef1234567890",
                        "commit": {
                            "message": "Update CKA curriculum objectives for Kubernetes 1.38",
                            "committer": {"date": "2026-12-18T12:00:00Z"},
                        },
                    }
                ]
            ).encode("utf-8")
        if "helm/helm/releases" in url or "helm/helm/commits" in url:
            return b"[]"
        raise AssertionError(f"Unexpected URL: {url}")

    res = kubedojo.collect_kubedojo(
        fetcher=fake_fetch,
        slugs=("cncf-curriculum", "helm"),
        now=now,
    )
    assert res.status == "ok"
    assert res.errors == ()
    assert [i.event_key for i in res.items] == ["kubedojo:cncf-curriculum:commit-abcdef1234"]
    assert res.items[0].urgency == "urgent"
    assert res.metadata["matched_by_slug"]["helm"] == 0


def test_drift_collector_honors_a1_held_prs_and_surfaces_real_monitor_alerts_and_journal_drift() -> None:
    """Defect class: drift collector reads nonexistent Monitor/journal fields (F5) or A1 held PRs trigger stale-PR alerts."""
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    # Real /api/orient?lean=true payload shape from lu_machinery/api/main.py.
    orient_payload = {
        "generated_at": "2026-12-19T12:00:00Z",
        "git": {
            "branch": "main",
            "head": "765a9e591",
            "ahead_of_origin": 2,
            "primary_checkout_dirty": True,
            "primary_checkout": {
                "role": "primary",
                "head_sha": "765a9e59148f",
                "dirty_count": 3,
            },
            "cwd_role": "primary",
        },
        "health": {
            "api": True,
            "mcp_sources": True,
            "git_core_bare_ok": False,
            "primary_integrity_ok": True,
            "venv_integrity_ok": True,
            "tmp_usability_ok": True,
            "backup_last_run": {"status": "failed", "exit_status": 1},
        },
        "runtime": {
            "agents": ["claude", "codex", "agy"],
            "headroom": {"claude": True, "codex": False},
            "unreadable": {"files": 1, "lines": 2, "records": 3},
        },
    }
    # Real /api/ops/v1/alerts payload shape from lu_machinery/api/ops_router.py.
    alerts_payload = {
        "status": "ok",
        "reason_code": None,
        "observed_at": "2026-12-19T12:00:00Z",
        "heartbeat": True,
        "stale_after_s": 120.0,
        "alerts": [
            {
                "alertname": "StateRootDiskHigh",
                "title": "State disk high",
                "meaning": "State volume above threshold",
                "next_step": "Check disk",
                "subject": None,
                "severity": "critical",
                "starts_at": "2026-12-19T10:00:00Z",
            }
        ],
    }
    # Real lu-driver-state journal list payload shape from lu_machinery/control_plane/driver_tracker.py (no status column).
    journal_entries = [
        {
            "id": 42,
            "occurred_at": "2026-12-18T10:00:00Z",
            "recorded_at": "2026-12-18T10:01:00Z",
            "project": "machinery",
            "type": "incident",
            "headline": "Runner disk full during CI sweep",
            "body": "Cleaned up worktrees.",
            "links": [],
            "author_seat": "infra",
            "source_key": None,
            "source_item_id": None,
            "corrects_id": None,
        },
        {
            "id": 43,
            "occurred_at": "2026-12-18T12:00:00Z",
            "recorded_at": "2026-12-18T12:01:00Z",
            "project": "machinery",
            "type": "landed",
            "headline": "Routine PR landed",
            "body": "",
            "links": [],
            "author_seat": "claude-cto",
            "source_key": None,
            "source_item_id": None,
            "corrects_id": None,
        },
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
        alerts_reader=lambda: alerts_payload,
        journal_reader=lambda _since: journal_entries,
        gh_runner=fake_gh,
        tracked_repos=(("public", "learn-ukrainian/learn-ukrainian.github.io"),),
        now=now,
    )
    assert res.status == "ok"
    by_key = {i.event_key: i for i in res.items}
    assert {
        "drift:20261219:primary-git-dirty",
        "drift:20261219:primary-git-branch-drift",
        "drift:20261219:monitor-health-degraded",
        "drift:20261219:runtime-usage-unreadable",
        "drift:20261219:monitor-open-alerts",
        "drift:20261219:journal-incidents",
        "drift:20261219:stale-prs-public",
        "drift:20261219:overdue-milestone-public",
    } <= set(by_key.keys())

    assert "3 dirty path(s)" in by_key["drift:20261219:primary-git-dirty"].summary
    assert "git_core_bare_ok" in by_key["drift:20261219:monitor-health-degraded"].summary
    assert "backup_last_run=failed" in by_key["drift:20261219:monitor-health-degraded"].summary
    assert by_key["drift:20261219:monitor-health-degraded"].urgency == "urgent"
    assert "StateRootDiskHigh" in by_key["drift:20261219:monitor-open-alerts"].summary
    assert by_key["drift:20261219:monitor-open-alerts"].urgency == "urgent"
    assert "Runner disk full" in by_key["drift:20261219:journal-incidents"].summary

    stale_item = by_key["drift:20261219:stale-prs-public"]
    assert "#9999" in stale_item.summary
    for held in ("13700", "13688", "13693", "13696"):
        assert held not in stale_item.summary
    assert len(res.metadata["held_prs_ignored"]) == 4
    assert all(i.topic == "servers" for i in res.items)


def test_default_journal_reader_paginates_all_entries_past_default_50_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: 7-day journal list truncates at default 50 entries and misses incidents past offset 50/100 (R2-3)."""
    monkeypatch.setattr(drift, "resolve_safe_executable", lambda name: "/usr/bin/lu-driver-state" if name else None)

    all_entries = [
        {
            "id": i + 1,
            "type": "incident" if i == 115 else "landed",
            "project": "machinery",
            "headline": f"Entry #{i + 1}",
        }
        for i in range(119)
    ]
    calls: list[list[str]] = []

    def fake_run(executable: str, args: Any, *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        args_list = list(args)
        calls.append(args_list)
        limit = int(args_list[args_list.index("--limit") + 1])
        offset = int(args_list[args_list.index("--offset") + 1])
        page = all_entries[offset : offset + limit]
        payload = {"schema": "journal.v1", "total": len(all_entries), "entries": page}
        return subprocess.CompletedProcess([executable, *args_list], 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(drift, "run_checked_command", fake_run)

    since = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    entries = drift._default_journal_reader(since)
    assert entries is not None
    assert len(entries) == 119
    assert len(calls) == 2
    assert calls[0] == [
        "journal",
        "list",
        "--json",
        "--since",
        "2026-12-12T12:00:00Z",
        "--limit",
        "100",
        "--offset",
        "0",
    ]
    assert calls[1] == [
        "journal",
        "list",
        "--json",
        "--since",
        "2026-12-12T12:00:00Z",
        "--limit",
        "100",
        "--offset",
        "100",
    ]
    # Incident past row 100 MUST be preserved.
    incidents = [e for e in entries if e["type"] == "incident"]
    assert [e["id"] for e in incidents] == [116]
