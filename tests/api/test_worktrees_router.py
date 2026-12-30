"""The worktree registry, ``/api/worktrees`` (#1313)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import lu_machinery.api.main as api_main
import lu_machinery.api.worktrees_router as worktrees_router

client = TestClient(api_main.app, raise_server_exceptions=False)


def test_worktrees_parses_porcelain_output(monkeypatch, tmp_path):
    """list_worktrees returns structured records with per-wt status."""
    # Build a fake porcelain block representing one primary + one sibling.
    primary = tmp_path / "main"
    sibling = tmp_path / "sibling"
    primary.mkdir()
    sibling.mkdir()

    porcelain = (
        f"worktree {primary}\n"
        "HEAD abc1234567890\n"
        "branch refs/heads/main\n"
        "\n"
        f"worktree {sibling}\n"
        "HEAD def9876543210\n"
        "branch refs/heads/feature-branch\n"
    )

    # Release-mode split (#4931): the router targets the live checkout.
    monkeypatch.setattr(
        api_main.app.state,
        "ctx",
        api_main.app.state.ctx.with_roots(live_repo_root=primary),
    )

    calls: list[list[str]] = []

    def fake_run(args, cwd, timeout_s=2.0):
        calls.append(args)
        if args[:1] == ["worktree"]:
            return 0, porcelain
        if args[:1] == ["status"]:
            # First worktree: clean. Second: modified one file + untracked.
            if Path(cwd) == sibling:
                return 0, " M scripts/foo.py\n?? scratch.txt\n"
            return 0, ""
        if args[:2] == ["log", "-1"]:
            if Path(cwd) == sibling:
                return 0, "def9876 2026-04-17T12:00:00+00:00 wip: feature work\n"
            return 0, "abc1234 2026-04-17T10:00:00+00:00 feat: initial\n"
        return 127, ""

    monkeypatch.setattr(worktrees_router, "_run", fake_run)

    resp = client.get("/api/worktrees")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2

    by_branch = {wt["branch"]: wt for wt in body["worktrees"]}
    main_wt = by_branch["main"]
    feature_wt = by_branch["feature-branch"]

    assert main_wt["is_primary"] is True
    assert main_wt["dirty"] is False
    assert main_wt["last_commit"]["sha"] == "abc1234"

    assert feature_wt["is_primary"] is False
    assert feature_wt["dirty"] is True
    assert "M" in feature_wt["change_types"]
    assert "??" in feature_wt["change_types"]
    assert feature_wt["last_commit"]["subject"] == "wip: feature work"


@pytest.mark.parametrize("fault", [
    subprocess.TimeoutExpired(cmd=["git"], timeout=2.0),
    FileNotFoundError("git not found"),
], ids=["timeout", "no-git"])
def test_worktrees_reports_a_failed_git_as_an_error_string(monkeypatch, tmp_path, fault):
    """Defect class: a slow or missing git turns the registry into a 500."""
    probed: list[Path] = []

    def fail(*_args, **kwargs):
        probed.append(kwargs["cwd"])
        raise fault

    # Its own checkout root gives each case its own cached snapshot.
    monkeypatch.setattr(api_main.app.state, "ctx", api_main.app.state.ctx.with_roots(live_repo_root=tmp_path))
    monkeypatch.setattr(worktrees_router.subprocess, "Popen", fail)

    response = client.get("/api/worktrees")
    # Real git fails in this non-repository with the same body: prove the fault ran.
    assert probed.count(tmp_path) == 1
    assert response.status_code == 200
    assert response.json()["worktrees"] == []
    assert response.json()["error"] == "git worktree list failed"
