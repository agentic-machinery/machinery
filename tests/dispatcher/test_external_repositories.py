"""External contributions stay on the registered sibling and out of fleet landing and public views."""

import json
import os
import subprocess
import sys
from urllib.parse import urlsplit

import pytest
import yaml

from lu_machinery.api.config import monitor_projects
from lu_machinery.common import git_credentials
from lu_machinery.config_layer.schemas import ConfigOverrideError, validate_config
from lu_machinery.dispatcher import checks, cli, git, store
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.opsec import git_push
from lu_machinery.opsec import prepublish as gate
from lu_machinery.orchestration import fleet_repos
from lu_machinery.publish import github
from lu_machinery.review import target_resolution
from tests.dispatcher.conftest import run_git
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.opsec_fixtures import TOKEN
from tests.opsec_fixtures import synthetic_opsec as synthetic_opsec
from tests.review.record_support import REPOSITORY, SHA, recorded_verdict

URL = f"https://github.com/{REPOSITORY}.git"
ROW = {"external": True, "github": REPOSITORY, "local_name": "contribution", "transport": "https", "visibility": "private"}
BASE = {"github": "unit/project", "local_name": "project", "role": "public-code", "default": True}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    file = tmp_path / "fleet.yaml"
    file.write_text(yaml.safe_dump({"version": 1, "repos": {
        "base": BASE, "example": ROW, "open": {**ROW, "local_name": "open", "visibility": "public", "github": "unit/open"},
    }}))
    monkeypatch.setattr(git_credentials, "CONFIG", file)
    monkeypatch.setattr(fleet_repos, "_CONFIG_PATH", file)
    monkeypatch.setattr(gate, "_PACKAGED_CATALOG_PATH", file)
    monkeypatch.setattr(gate, "_catalog_path", lambda: file)
    monkeypatch.setattr(git, "_fleet_repos_path", lambda: file)
    return file


@pytest.mark.parametrize("change", [
    {"external": "true"}, {"visibility": None}, {"default": True}, {"security_alerts": True},
    {"verdict_recorder": True}, {"local_name": "../other"}, {"transport": "file"},
    {"alternate_github": "unit/alias"}, {"github": "unit/other.git"}, {"role": "public-code"},
])
def test_malformed_contribution_cannot_grant_a_checkout_or_publication(registry, change):
    data = {"version": 1, "repos": {"base": BASE, "example": {**ROW, **change}}}
    registry.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigOverrideError, match="external"):
        validate_config("fleet_repos.yaml", data, registry)
    with pytest.raises(ValueError, match="external"):
        git.resolve_repo("example")
    with pytest.raises(gate.PublishBlocked):
        gate.external_repositories()


@pytest.mark.parametrize("change", [{"github": "unit/PROJECT"}, {"local_name": "Project"}])
def test_external_cannot_share_internal_origin_or_checkout(registry, change):
    registry.write_text(yaml.safe_dump({"version": 1, "repos": {"base": BASE, "example": {**ROW, **change}}}))
    with pytest.raises(ValueError, match=r"invalid fleet repository registry|duplicate external checkout"):
        git.resolve_repo("example")


@pytest.mark.parametrize(("key", "slug", "visibility"), [
    ("nadir-geoai", "dmarton42/NADIR_geoai", "private"),
    ("slovko", "lang-uk/slovko-website", "public"),
])
def test_shipped_contributions_cannot_merge_or_administer_upstream(key, slug, visibility, synthetic_opsec):
    path = git_credentials.CONFIG
    validate_config("fleet_repos.yaml", yaml.safe_load(path.read_text()), path)
    repo = fleet_repos.load_fleet_repos(path)[key]
    assert repo.github == slug and repo.authorized_visibility == visibility and repo.external
    assert key in monitor_projects().hidden and not repo.security_alerts
    for verb in github.REPO_ADMIN_VERBS:
        with pytest.raises(gate.PublishBlocked, match="External"):
            github._repo_admin_row(verb, key)
    with pytest.raises(gate.PublishBlocked, match="External"):
        github._transfer_endpoint(key, {})
    writes = []
    runner = _publisher_transport([], writes, iter(()))
    github.publish("pr-comment", repo=slug, number=4, body="Text", runner=runner)
    for queue in ("true", "false"):
        with pytest.raises(gate.PublishBlocked, match="External"):
            github.publish("pr-merge", repo=slug, number=4, match_head=SHA, expect_queue=queue, runner=runner)
    assert len(writes) == 1 and writes[0][2] == "comment"


def test_public_upstream_never_exposes_work_and_private_upstream_never_bypasses_scan(registry, monkeypatch, synthetic_opsec):
    monkeypatch.setattr(git_credentials, "real_gh", lambda _: "/usr/bin/gh")
    assert git_credentials.verification_credentials(URL)
    for wrong in (URL + "/other", URL.replace("github.com", "elsewhere.invalid"), URL.replace("owner/", "other/")):
        assert not git_credentials.verification_credentials(wrong)
    projects = monitor_projects()
    assert projects.hidden == {"open", "example"}
    for key in ("open", "example"):
        repo = fleet_repos.load_fleet_repos()[key]
        assert repo.external and not repo.security_alerts and repo.authorized_visibility == ("public" if key == "open" else "private")
        assert checks._is_private_repo(gate.catalog()[key]) == (key == "example")
        assert git_credentials.repository_registry(registry)[key]["verdict_recorder"] is False
        assert not gate.is_private(repo.github)
        with pytest.raises(gate.PublishBlocked, match="OPSEC blocked"):
            gate.check_texts(repo.github, [TOKEN])
        assert projects.repository_rows([{"key": key, "repository": repo.github, "private": False}], "pull_requests") == []


@pytest.fixture
def sibling(configured_roots, registry, monkeypatch, tmp_path):
    monkeypatch.setenv("LU_REPOS_ROOT", str(tmp_path))
    monkeypatch.setenv("LU_STATE_ROOT", str(configured_roots.primary))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(store, "retention_hold_disposition", lambda _: None)
    root = tmp_path / "contribution"
    root.mkdir()
    run_git(root, "init", "-b", "main")
    run_git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
    run_git(root, "remote", "add", "origin", URL.replace("owner/", "wrong/"))
    with pytest.raises(ValueError, match="origin"):
        git.resolve_repo("example")
    run_git(root, "remote", "set-url", "origin", URL)
    # A non-main upstream start is resolved from the durable checkout without a network fetch.
    run_git(root, "update-ref", "refs/remotes/origin/trunk", "HEAD")
    return root


def test_external_dry_run_requires_explicit_ownership_before_planning(sibling, monkeypatch, capsys, hermetic_monitor):
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.delenv("LU_PLACEMENT_SETTINGS", raising=False)
    args = ["dispatch", "--agent", "codex", "--model", current_sol(), "--mode", "workspace-write",
            "--task-id", "contribute", "--repo", "example", "--base", "origin/trunk", "--worktree", "--dry-run",
            "--prompt", "Update the contribution."]
    assert cli.main(args) == 2
    assert "external repository writes require --owned-path" in capsys.readouterr().err
    assert cli.main([*args, "--owned-path", "src"]) == 0
    assert str(sibling / ".worktrees/dispatch/codex/contribute") in capsys.readouterr().out
    assert not (sibling / ".worktrees").exists()


def test_external_dispatch_refuses_symlinks_and_linked_worktrees(sibling, tmp_path):
    real = sibling.rename(tmp_path / "elsewhere")
    sibling.symlink_to(real)
    with pytest.raises(ValueError, match="primary sibling"):
        git.resolve_repo("example")
    sibling.unlink()
    run_git(real, "worktree", "add", "--detach", str(sibling), "HEAD")
    with pytest.raises(ValueError, match="primary sibling"):
        git.resolve_repo("example")


def test_sibling_dispatch_review_and_settlement_use_same_checkout(configured_roots, registry, sibling, tmp_path):
    root = sibling
    primary, row = git.resolve_repo("example")
    assert primary == root and row["external"]
    assert target_resolution.resolve_review_repository(configured_roots.primary, "example", mode="pr") == primary
    path, branch, sha = git.worktree_plan(primary, "codex", "contribute", "origin/trunk")
    assert path == root / ".worktrees/dispatch/codex/contribute"
    git.create_worktree(primary, path, branch, sha, deploy_agents=True)
    spec = TaskSpec("contribute", "codex", "fixture", "high", "workspace-write", path, registry, tmp_path / "reply")
    record = store.new_record(spec, row, branch, sha, {"owned_path": ["src"], "research_owned_path": []})
    assert record["owned_paths"] == ["src"] and record["worktree_remote_url"] == URL
    assert record["repository"] == REPOSITORY and record["repo"] == "example"
    assert git.settle_worktree(record)["worktree_disposition"] == "removed"
    assert not path.exists() and run_git(root, "branch", "--show-current") == "main"


@pytest.mark.parametrize("url", [URL, f"ssh://git@github.com/{REPOSITORY}.git", f"git@github.com:{REPOSITORY}"])
def test_external_origin_cannot_redirect_a_comment_to_another_repository(registry, tmp_path, url):
    root = tmp_path / "contribution"
    root.mkdir()
    run_git(root, "init", "-b", "main")
    run_git(root, "remote", "add", "origin", url)
    with pytest.raises(gate.PublishBlocked, match="another destination"):
        github.publish("pr-comment", cwd=root, repo="unit/other", number=4, body="Text",
                       runner=lambda *_a, **_kw: pytest.fail("unexpected request"))


def test_external_push_rejects_wrong_repository_tags_deletions_and_other_branches(registry, tmp_path, monkeypatch, synthetic_opsec):
    root = tmp_path / "checkout"
    root.mkdir()
    run_git(root, "init", "-b", "codex/change")
    run_git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
    run_git(root, "remote", "add", "origin", URL)
    sha = run_git(root, "rev-parse", "HEAD")
    monkeypatch.chdir(root)
    env = {**os.environ, "LU_OPSEC_REAL_GIT": git.GIT_BINARY}
    line = f"HEAD {sha} refs/heads/codex/change {'0' * 40}\n"
    with pytest.raises(gate.PublishBlocked, match="external push"):
        git_push.scan_push(["origin", URL], line.encode(), env)
    run_git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    git_push.scan_push(["origin", URL], line.encode(), env, public_repository=None)
    for url, data in (
        (URL.replace("owner/", "other/"), line), (URL, line.replace("codex/change", "main")),
        (URL, line.replace("heads/", "tags/")), (URL, line * 2), (URL, line.replace(sha, SHA)),
        (URL, line.replace("0" * 40, SHA)),
        (URL, f"(delete) {'0' * 40} refs/heads/codex/change {sha}\n"),
    ):
        with pytest.raises(gate.PublishBlocked, match="external push"):
            git_push.scan_push(["origin", url], data.encode(), env)
    run_git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/codex/change")
    with pytest.raises(gate.PublishBlocked, match="external push"):
        git_push.scan_push(["origin", URL], line.encode(), env)
    run_git(root, "remote", "set-url", "--push", "origin", URL)
    with pytest.raises(gate.PublishBlocked, match="registered origin"):
        git_push.scan_push(["origin", URL], line.encode(), env)


@pytest.mark.parametrize(("verb", "fields"), [
    ("pr-create", dict(title="Change", body="Text", base="main", head="topic")),
    ("pr-create", dict(title="Change", body="Text", base="main", head="other:topic", draft=True)),
    ("pr-edit", dict(number=4, add_labels=["merge"])), ("pr-edit", dict(number=4, milestone="Release")),
    ("pr-merge", dict(number=4, match_head=SHA, expect_queue="false")),
    ("pr-merge", dict(number=4, match_head=SHA, expect_queue="true")),
    ("label-create", dict(name="merge", color="ffffff")), ("branch-delete", dict(branch="topic")),
    ("issue-create", dict(title="Example", body="Text")),
    ("commit-status", dict(sha=SHA, state="success", context="ci", description="OK")),
])
def test_external_maintainer_actions_never_reach_transport(registry, verb, fields):
    with pytest.raises(gate.PublishBlocked, match="External"):
        github.publish(verb, repo=REPOSITORY, runner=lambda *_a, **_kw: pytest.fail("unexpected request"), **fields)


def _publisher_transport(comments, writes, heads, *, head_repo=REPOSITORY):
    def send(argv, **kwargs):
        if argv[:4] == ["gh", "api", "--method", "GET"]:
            path = urlsplit(argv[4]).path
            if path == "user":
                data = {"login": "fleet"}
            elif path.endswith("/pulls/4"):
                repo = {"full_name": REPOSITORY}
                data = {"number": 4, "state": "open", "draft": True,
                        "head": {"sha": next(heads), "repo": {"full_name": head_repo}},
                        "base": {"repo": repo}}
            elif path.endswith("/comments"):
                data = [comments]
            elif path.endswith("/files"):
                data = [[{"filename": "CHANGELOG.md", "status": "modified"}]]
            elif "/compare/" in path:
                data = {"files": [{"filename": "CHANGELOG.md", "status": "modified"}]}
            elif path.endswith("/pulls"):
                data = [[]] if "--slurp" in argv else []
            else:
                pytest.fail(f"unexpected read {path}")
        else:
            writes.append(argv)
            data = {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")
    return send


def test_profile_cannot_remove_or_bypass_contribution_limits(registry, tmp_path, monkeypatch):
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"repos": {
        "base": BASE, "example": {**ROW, "external": False}, "extra": {**ROW, "github": "unit/another"},
    }}))
    monkeypatch.setattr(gate, "_catalog_path", lambda: profile)
    for slug in (REPOSITORY, "unit/another"):
        with pytest.raises(gate.PublishBlocked, match="External"):
            github.publish("label-create", repo=slug, name="merge", color="ffffff",
                           runner=lambda *_a, **_kw: pytest.fail("unexpected request"))


def test_external_verdict_marker_requires_typed_comment_carrier(registry, synthetic_opsec):
    body = recorded_verdict(SHA, "APPROVED")["body"]
    writes = []
    runner = _publisher_transport([], writes, iter(()))
    for verb in ("pr-comment", github.CF_VERDICT_RECORD_VERB):
        with pytest.raises(gate.PublishBlocked):
            github.publish(verb, repo=REPOSITORY, number=4, body=body, runner=runner)
    github.publish(github.CF_VERDICT_RECORD_VERB, repo=REPOSITORY, number=4,
                   body=github.CfVerdictRecord(body), runner=runner)
    assert len(writes) == 1 and f"repos/{REPOSITORY}/issues/4/comments" in writes[0]


def test_external_draft_edit_comment_keep_scans_and_destination(registry, synthetic_opsec):
    writes = []
    runner = _publisher_transport([], writes, iter(()))
    github.publish("pr-create", repo=REPOSITORY, title="Example", body="Text", base="main",
                   head="codex/change", draft=True, runner=runner)
    github.publish("pr-edit", repo=REPOSITORY, number=4, title="Edited", runner=runner)
    github.publish("pr-comment", repo=REPOSITORY, number=4, body="Text", runner=runner)
    with pytest.raises(gate.PublishBlocked, match="OPSEC blocked"):
        github.publish("pr-comment", repo=REPOSITORY, number=4, body=TOKEN, runner=runner)
    assert [argv[2] for argv in writes] == ["create", "edit", "comment"]
    assert "--draft" in writes[0]
    assert all(argv[argv.index("--repo") + 1] == REPOSITORY for argv in writes)


@pytest.mark.parametrize("case", ["missing", "rejected", "other-head", "moved", "edited", "forged", "fork", "approved"])
def test_external_ready_checks_even_trivial_drafts_and_rereads_head(registry, synthetic_opsec, case):
    comments = [] if case == "missing" else [
        {"id": 1, **recorded_verdict("b" * 40 if case == "other-head" else SHA,
                                     "CHANGES_REQUESTED" if case == "rejected" else "APPROVED", edited=case == "edited")}
    ]
    if case == "forged":
        comments[0]["user"] = {"login": "other"}
    writes = []
    runner = _publisher_transport(comments, writes, iter((SHA, "c" * 40 if case == "moved" else SHA)),
                                  head_repo="other/repo" if case == "fork" else REPOSITORY)
    if case == "approved":
        github.publish("pr-ready", repo=REPOSITORY, number=4, runner=runner)
        assert len(writes) == 1 and writes[0][:4] == ["gh", "pr", "ready", "4"]
    else:
        with pytest.raises(gate.PublishBlocked, match="External PR"):
            github.publish("pr-ready", repo=REPOSITORY, number=4, runner=runner)
        assert not writes
