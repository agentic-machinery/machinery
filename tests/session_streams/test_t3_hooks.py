"""The checks of a seat whose repository names none of its own (machinery and machinery-infra)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.agent_deploy import plan
from lu_machinery.session_streams import t3_hooks


def git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@localhost")
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository without a deployment descriptor, on main, on a host with a hook interpreter."""
    monkeypatch.setattr(plan, "hook_interpreter", lambda: Path(sys.executable))
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("text")
    publish(root)
    return root


def publish(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-qm", "state")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def test_a_repository_without_a_descriptor_gets_every_mandatory_hook_of_the_release(project, tmp_path):
    """A seat that starts with fewer hooks than the release demands would run unguarded and look healthy."""
    settings, folder, digest = t3_hooks.read(project, tmp_path / "seat")
    assert digest == t3_hooks.digest(folder)
    required = plan.release_inputs()[1]["required_hooks"]["claude"][".claude/settings.json"]
    for need in required:
        matching = [
            hook
            for group in settings["hooks"][need["path"][-1]]
            if {key: value for key, value in group.items() if key != "hooks"} == need["group"]
            for hook in group["hooks"]
        ]
        for hook in need["hooks"]:
            name = hook["command"].rsplit("/", 1)[-1].rsplit(" ", 1)[-1]
            (found,) = [item for item in matching if name in item["command"]]
            assert {k: v for k, v in found.items() if k != "command"} == {
                k: v for k, v in hook.items() if k != "command"
            }
            if ".claude/" in hook["command"]:
                assert (folder / ".claude/hooks" / name).is_file() and str(folder) in found["command"]


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("object", "cannot read deployment inputs"),
        ("link", "symlink or special file"),
        ("format", "invalid JSON"),
        ("providers", "descriptor requires"),
        ("own-settings", "no agents_extensions/deployment.v1.json that names"),
        ("parent", "non-directory deployment path"),
    ],
)
def test_only_a_proved_absence_counts_as_no_descriptor(project, tmp_path, fault, reason):
    """An unreadable, damaged or misplaced descriptor must not pass for a repository without checks."""
    path = project / plan.DESCRIPTOR
    if fault == "own-settings":
        path = project / ".claude/settings.json"
    if fault == "parent":
        path.parent.write_text("a file where the folder belongs")
    else:
        path.parent.mkdir()
        if fault == "link":
            path.symlink_to("elsewhere.json")
        else:
            path.write_text({"format": "{", "providers": '{"providers": ["claude"]}'}.get(fault, "{}"))
    publish(project)
    if fault == "object":
        tree = git(project, "rev-parse", "HEAD:agents_extensions").strip()
        (project / ".git/objects" / tree[:2] / tree[2:]).unlink()
    with pytest.raises(t3_hooks.HookSetError, match=reason):
        t3_hooks.read(project, tmp_path / "seat")


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("git commit -am direct", 2),
        ("cd /tmp && git -C {project} commit -m direct", 2),
        ("FOO=1 git -c user.name=x commit --allow-empty -m direct", 2),
        ("cd {worktree}; cd - ; git commit -m where", 2),
        ('cd "$(cat folder)" && git commit -m unknown', 2),
        ("git -C {worktree} commit -m work", 0),
        ("cd {worktree} && git commit -m work", 0),
        ("cd .worktrees/dispatch/claude/work && git commit -m work", 0),
        ("cd docs && git commit -m direct", 2),
        ("git log --grep commit", 0),
        ("echo 'git commit -m x'", 0),
        ("git status", 0),
    ],
)
def test_the_seat_refuses_a_commit_on_main_of_its_project_only(project, tmp_path, monkeypatch, command, code):
    """The release has no check against a direct commit to main. Work in a worktree must stay possible."""
    worktree = project / ".worktrees/dispatch/claude/work"
    (project / "docs").mkdir()
    git(project, "worktree", "add", "-q", "-b", "work", str(worktree))
    settings, _, _ = t3_hooks.read(project, tmp_path / "seat")
    (hook,) = [
        hook
        for group in settings["hooks"]["PreToolUse"]
        for hook in group["hooks"]
        if t3_hooks.__name__ in hook["command"]
    ]
    assert hook["onFailure"] == "block"
    payload = {"cwd": str(project), "tool_input": {"command": command.format(project=project, worktree=worktree)}}
    monkeypatch.delenv("CDPATH", raising=False)
    # -I drops the checkout from the import path, so the command's own module is named again here.
    ran = subprocess.run(
        ["/bin/sh", "-c", hook["command"].replace(" -I ", " ", 1)],
        input=json.dumps(payload), capture_output=True, text=True, check=False,
        cwd=Path(t3_hooks.__file__).parents[2], timeout=60,
    )  # fmt: skip
    assert ran.returncode == code, ran.stderr
