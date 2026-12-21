"""External contributions stay on the registered sibling and out of fleet landing and public views."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
import yaml

from lu_machinery.api.config import monitor_projects
from lu_machinery.common import git_credentials
from lu_machinery.config_layer.schemas import validate_config
from lu_machinery.dispatcher import cli, git, store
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
ROW = {"external": True, "github": REPOSITORY, "local_name": "contribution", "visibility": "private"}
BASE = {"github": "unit/project", "local_name": "project", "role": "public-code", "default": True}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    file = tmp_path / "fleet_repos.yaml"
    _write_rows(file, ROW)
    monkeypatch.setattr(git_credentials, "CONFIG", file)
    monkeypatch.setattr(fleet_repos, "_CONFIG_PATH", file)
    monkeypatch.setattr(gate, "_PACKAGED_CATALOG_PATH", file)
    monkeypatch.setattr(gate, "_catalog_path", lambda: file)
    monkeypatch.setattr(git, "_fleet_repos_path", lambda: file)
    return file


def _write_rows(path, example):
    data = {"version": 1, "repos": {
        "base": BASE, "example": example,
        "open": {**ROW, "local_name": "open", "visibility": "public", "github": "unit/open"},
    }}
    path.write_text(yaml.safe_dump(data))
    return data


@pytest.mark.parametrize("change", [
    {"external": "true"}, {"visibility": None}, {"default": True}, {"security_alerts": 1},
    {"monitor": {"visible": True}}, {"verdict_recorder": "false"}, {"local_name": "../other"},
    {"transport": "file"}, {"alternate_github": "unit/alias"}, {"github": "unit/other.git"},
    {"local_name": "too.dotted"}, {"worktree_registry": ".git/config"}, {"local_name": "Project"}, {"github": "unit/PROJECT"},
    {"repository_id": True}, {"draft_until_approval": 1}, {"review_risk": "none"},
    {"publisher_verbs": "pr-edit"}, {"publisher_verbs": ["pr-edit", "pr-edit"]},
    {"publisher_verbs": ["pr-merge"]}, {"publisher_verbs": ["label-create"]},
    {"publisher_verbs": ["repo-transfer"]}, {"publisher_verbs": ["commit-status"]},
])
def test_malformed_contribution_cannot_grant_a_checkout_or_publication(registry, change):
    data = _write_rows(registry, {**ROW, **change})
    with pytest.raises(ValueError, match="repos") as schema_error:
        validate_config("fleet_repos.yaml", data, registry)
    rejection = r"invalid .*repository|invalid_monitor_|external must|ambiguous external"
    with pytest.raises(ValueError, match=rejection) as dispatch_error:
        git.resolve_repo("example")
    assert str(dispatch_error.value) in str(schema_error.value)
    with pytest.raises(gate.PublishBlocked):
        gate.external_repositories()


def test_public_upstream_never_exposes_work_and_private_upstream_never_bypasses_scan(registry, monkeypatch, synthetic_opsec):
    monkeypatch.setattr(git_credentials, "real_gh", lambda _: "/usr/bin/gh")
    assert git_credentials.verification_credentials(URL)
    for wrong in (URL + "/other", URL.replace("github.com", "elsewhere.invalid"), URL.replace("owner/", "other/")):
        assert not git_credentials.verification_credentials(wrong)
    projects = monitor_projects()
    assert projects.hidden == {"open", "example"}
    for key in ("open", "example"):
        repo = fleet_repos.load_fleet_repos()[key]
        assert repo.external and not repo.security_alerts and repo.review_risk == "critical"
        assert gate.catalog()[key]["verdict_recorder"] is False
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
    run_git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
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
            elif path.endswith("/issues/42"):
                data = {"number": 42, "state": "open"}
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
            elif path.endswith(("/pulls", "/issues/42/timeline")):
                data = [[]] if "--slurp" in argv else []
            else:
                pytest.fail(f"unexpected read {path}")
        else:
            writes.append(argv)
            data = {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")
    return send


def test_external_draft_edit_comment_keep_scans_and_destination(registry, synthetic_opsec):
    writes = []
    runner = _publisher_transport([], writes, iter(()))
    with pytest.raises(gate.PublishBlocked, match="PR_ISSUE_LINK_REQUIRED"):
        github.publish("pr-create", repo=REPOSITORY, title="Example", body="Text", base="main",
                       head="codex/change", draft=True, runner=runner)
    github.publish("pr-create", repo=REPOSITORY, title="Example", body="Refs #42", base="main",
                   head="codex/change", draft=True, runner=runner)
    github.publish("pr-edit", repo=REPOSITORY, number=4, title="Edited", runner=runner)
    github.publish("pr-comment", repo=REPOSITORY, number=4, body="Text", runner=runner)
    with pytest.raises(gate.PublishBlocked, match="OPSEC blocked"):
        github.publish("pr-comment", repo=REPOSITORY, number=4, body=TOKEN, runner=runner)
    assert [argv[2] for argv in writes] == ["create", "edit", "comment"]
    assert "--draft" in writes[0]
    assert all(argv[argv.index("--repo") + 1] == REPOSITORY for argv in writes)


@pytest.mark.parametrize("case", ["missing", "rejected", "other-head", "moved", "edited", "forged", "fork", "same-family", "approved"])
def test_external_ready_checks_even_trivial_drafts_and_rereads_head(registry, synthetic_opsec, case):
    comments = [] if case == "missing" else [
        {"id": 1, **recorded_verdict("b" * 40 if case == "other-head" else SHA,
                                     "CHANGES_REQUESTED" if case == "rejected" else "APPROVED", edited=case == "edited")}
    ]
    if case == "forged":
        comments[0]["user"] = {"login": "other"}
    if case == "same-family":
        from lu_machinery.review.record_cf_verdict import build_comment

        comments[0]["body"] = build_comment(
            sha=SHA, task_id="other-reviewer", started="2026-09-23T11:00:00.000001+00:00",
            verdict="APPROVED", model=current_sol(), family="openai", author_models=("gpt-6.3-astra",),
            reply="VERDICT: APPROVED",
        )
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


def test_external_overrides_change_only_the_declaring_target(registry, synthetic_opsec):
    """An opt-in for one public upstream must not widen its neighbor's authority."""
    from lu_machinery.fleet_comms.review_publication import DEFAULT_STATUS_CONTEXT

    row = {**ROW, "visibility": "public", "security_alerts": True, "verdict_recorder": True,
           "draft_until_approval": False, "publisher_verbs": ["pr-create", "pr-ready", "pr-comment"],
           "monitor": {"visible": True, "key": "ex", "name": "Example", "accent": "#123456",
                       "sources": ["pull_requests"]}}
    del row["local_name"]
    data = _write_rows(registry, row)
    validate_config("fleet_repos.yaml", data, registry)
    repo = fleet_repos.load_fleet_repos()["example"]
    assert repo.local_name == "example" and repo.security_alerts and repo.verdict_recorder
    projects = monitor_projects()
    assert projects.hidden == {"open"}
    assert projects.public_key("example", REPOSITORY, "pull_requests") == "ex"
    writes = []
    runner = _publisher_transport([], writes, iter(()))
    github.publish("pr-create", repo=REPOSITORY, title="Example", body="Refs #42", base="main",
                   head="codex/change", runner=runner)
    assert "--draft" not in writes[0]
    github.publish("pr-ready", repo=REPOSITORY, number=4, runner=runner)
    github.publish("commit-status", repo=REPOSITORY, sha=SHA, state="success",
                   context=DEFAULT_STATUS_CONTEXT, description="Approved", runner=runner)
    with pytest.raises(gate.PublishBlocked, match="External"):
        github.publish("commit-status", repo=REPOSITORY, sha=SHA, state="success",
                       context="upstream-ci", description="OK", runner=runner)
    with pytest.raises(gate.PublishBlocked, match="External"):
        github.publish("pr-edit", repo=REPOSITORY, number=4, title="Edit", runner=runner)
    with pytest.raises(gate.PublishBlocked, match="External"):
        github.publish("pr-create", repo="unit/open", title="Example", body="Text", base="main",
                       head="codex/change", runner=runner)
    assert len(writes) == 3


def test_external_typed_verdict_cannot_be_substituted_by_an_ordinary_comment(registry, synthetic_opsec):
    writes = []
    runner = _publisher_transport([], writes, iter(()))
    body = recorded_verdict(SHA, "APPROVED")["body"]
    github.publish(github.CF_VERDICT_RECORD_VERB, repo=REPOSITORY, number=4,
                   body=github.CfVerdictRecord(body), runner=runner)
    with pytest.raises(gate.PublishBlocked):
        github.publish(github.CF_VERDICT_RECORD_VERB, repo=REPOSITORY, number=4, body=body, runner=runner)
    with pytest.raises(gate.PublishBlocked):
        github.publish("pr-comment", repo=REPOSITORY, number=4, body=body, runner=runner)
    assert len(writes) == 1


@pytest.mark.parametrize(("floor", "expected"), [(None, "high"), ("medium", "medium"), ("low", "low")])
def test_external_docs_and_deletions_cannot_waive_the_review_floor(registry, floor, expected, monkeypatch, capsys):
    from lu_machinery.review import record_cf_verdict, tiers

    if floor:
        _write_rows(registry, {**ROW, "review_risk": floor})
    adapter = record_cf_verdict.GitHubAdapter(registry.parent)
    rows = []
    monkeypatch.setattr(adapter, "pr_file_rows", lambda *_: rows)
    for path, status in (("CHANGELOG.md", "modified"), ("docs/guide.md", "modified"), ("src/item.py", "removed")):
        rows[:] = [{"filename": path, "status": status}]
        assert record_cf_verdict._pr_files_and_tier(adapter, REPOSITORY, 4)[1] == expected
    files = registry.with_suffix(".json")
    files.write_text(json.dumps(rows))
    assert tiers.main(["--rows-file", str(files), "--repository", REPOSITORY]) == 0
    assert json.loads(capsys.readouterr().out)["risk"] == (floor or "critical")


@pytest.mark.parametrize(("floor", "requested", "path", "expected"), [
    (None, "low", "src/code.py", "critical"),
    ("medium", "low", "src/code.py", "medium"),
    ("medium", "high", "src/code.py", "high"),
    ("low", "low", ".githooks/pre-push", "critical"),
])
def test_external_review_floor_never_weakens_explicit_or_security_risk(
    registry, configured_roots, floor, requested, path, expected,
):
    from lu_machinery.review import reviewer_resolver as resolver
    from tests.claude_route_accounts import HOST_ACCOUNT

    if floor is not None:
        _write_rows(registry, {**ROW, "review_risk": floor})
    inputs = resolver.ResolverInputs(author_model=current_sol(), repository=REPOSITORY, risk=requested,
                                     changed_paths=(path,), structural=True, claude_account=HOST_ACCOUNT)
    assert resolver.resolve_reviewer(inputs).resolved_risk == expected
    if expected == "critical":
        routine_only = replace(resolver.REVIEW_CANDIDATES["claude-opus-5-5"], model_roles=frozenset({"routine_review"}))
        result = resolver.evaluate_candidate(routine_only, inputs)
        assert result.status == "excluded" and "review role" in result.reason


def test_external_push_branch_binds_advertised_default_and_exact_origin(sibling, monkeypatch, registry):
    """A CLI push may send one checked-out tip, never the default or a disabled branch."""
    from lu_machinery.dispatcher import write_boundary

    tree, branch, head = git.worktree_plan(sibling, "codex", "change", "origin/trunk")
    git.create_worktree(sibling, tree, branch, head)
    monkeypatch.chdir(tree)
    pushes = []
    upstream = "trunk"
    host_git = write_boundary._git

    def transport(cwd, *args, **kwargs):
        if not kwargs.get("network"):
            return host_git(cwd, *args, **kwargs)
        assert args[-2] == URL
        if "--symref" in args:
            return f"ref: refs/heads/{upstream}\tHEAD\n{head}\tHEAD\n"
        if "push" in args:
            pushes.append(args[-3:])
        return ""

    monkeypatch.setattr(write_boundary, "_git", transport)
    monkeypatch.setattr(git_credentials, "real_gh", lambda _: "/usr/bin/gh")
    argv = ["push-branch", "--repo", REPOSITORY, "--branch", branch]
    from lu_machinery.dispatcher import ownership

    monkeypatch.delenv(ownership.TASK_ID_ENV, raising=False)
    assert github.main(argv) == 0
    monkeypatch.setenv(ownership.TASK_ID_ENV, "change")
    monkeypatch.setattr(ownership, "_task_record", lambda _: {
        "mode": "workspace-write", "worktree_branch": branch, "worktree_remote_url": URL, "owned_paths": ["src"],
    })
    monkeypatch.setattr(ownership, "_pushed_paths", lambda *_: ["unowned.txt"])
    assert github.main(argv) == 2
    monkeypatch.delenv(ownership.TASK_ID_ENV)
    upstream = branch
    assert github.main(argv) == 2
    assert github.main(["push-branch", "--repo", "unit/open", "--branch", branch]) == 2
    _write_rows(registry, {**ROW, "publisher_verbs": []})
    assert github.main(argv) == 2
    assert pushes == [(f"--force-with-lease=refs/heads/{branch}:", URL, f"{head}:refs/heads/{branch}")]


@pytest.mark.parametrize("verb", ["repo-create", "repo-transfer"])
def test_external_admin_alias_never_grants_repository_control(registry, verb):
    with pytest.raises(gate.PublishBlocked, match="External"):
        github._repo_admin_row(verb, "example")
    with pytest.raises(gate.PublishBlocked, match="External"):
        github._transfer_endpoint("example", {})


def test_external_symlinks_and_linked_checkouts_cannot_replace_the_primary(sibling, configured_roots):
    moved = sibling.rename(sibling.with_name("elsewhere"))
    sibling.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ValueError, match="primary sibling"):
        git.resolve_repo("example")
    with pytest.raises(fleet_repos.FleetRepoError, match="physical sibling"):
        fleet_repos.resolve_fleet_repo("example", primary_root=configured_roots.primary)
    sibling.unlink()
    run_git(moved, "worktree", "add", "--detach", str(sibling), "HEAD")
    with pytest.raises(ValueError, match="primary sibling"):
        git.resolve_repo("example")
    with pytest.raises(fleet_repos.MissingFleetCheckout, match="primary sibling"):
        fleet_repos.resolve_fleet_repo("example", primary_root=configured_roots.primary)
