"""The checks of a seat's repository, read from origin/main and never from its working folder."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data

PROTECTED = "refs/remotes/origin/main"
_IN_PROJECT = re.compile(r"(\"?)\$\{?CLAUDE_PROJECT_DIR\}?(\"?)/\.claude/")


class HookSetError(ValueError):
    """The repository's checks cannot be read or run. The seat must not start."""


def digest(root: Path) -> str:
    """Names, modes and bytes. The gate compares this before each tool call."""
    found = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise HookSetError("unexpected entry in the hook folder")
        name = path.relative_to(root).as_posix()
        found.update(
            f"{name}\0{stat.S_IMODE(info.st_mode):o}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode()
        )
    return found.hexdigest()


def _release_only(folder: Path, project: Path) -> None:
    """Write the deployment sources of a repository that brings nothing: the release's mandatory hooks.

    The release forbids writes into the project folder but no commit there, so the seat gets that check beside them.
    """
    from lu_machinery.agent_deploy.plan import DESCRIPTOR, release_inputs

    command = shlex.join([sys.executable, "-I", "-m", __spec__.name, str(project)])
    seconds = load_config_data("t3_seats.yaml")["command_seconds"]
    commit = {"type": "command", "command": command, "timeout": seconds, "onFailure": "block"}
    hooks: dict[str, list[dict[str, Any]]] = {"PreToolUse": [{"matcher": "Bash", "hooks": [commit]}]}
    for need in release_inputs()[1]["required_hooks"]["claude"][".claude/settings.json"]:
        hooks.setdefault(need["path"][-1], []).append({**need["group"], "hooks": need["hooks"]})
    own = {"path": "own", "required": True}
    for name, value in {
        DESCRIPTOR: {"providers": ["claude"], "sources": {"claude": own}, "preserve": []},  # not-a-parameter: all seats
        "own/settings.json": {"hooks": hooks},
    }.items():
        path = folder / name
        path.parent.mkdir()
        path.write_text(json.dumps(value))


def read(project: Path, folder: Path) -> tuple[dict[str, Any], Path, str]:
    """Render the deployed settings and scripts of origin/main into ``folder``.

    Returns the settings the seat gets, the scripts' folder and its digest.
    The deployment planner composes product and release hooks as on every host.
    A repository without a descriptor brings no checks of its own and gets those of the release.
    """
    from lu_machinery.agent_deploy.plan import DESCRIPTOR, CommitInputs, Invalid, Tree, build, decode

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    commit = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--verify", "--end-of-options", PROTECTED + "^{commit}"],
        env=env, capture_output=True, text=True, check=True, timeout=30,  # not-a-parameter: bound of one local Git read
    ).stdout.strip()  # fmt: skip
    folder.mkdir(mode=0o700, exist_ok=True)
    source = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        # The planner also looks at local overrides in its target. This one has none.
        with tempfile.TemporaryDirectory(dir=folder) as name:
            target_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                target_tree = Tree(target_fd)
                published = CommitInputs(Tree(source), commit)
                inputs: Tree | CommitInputs = published
                # None is proof: every Git object on the way was read and matched its ID. A failed read raises.
                if published.read(DESCRIPTOR) is None:
                    if published.lookup(".claude") is not None:
                        raise HookSetError(
                            f"origin/main has a .claude folder but no {DESCRIPTOR} that names its checks"
                        )
                    _release_only(Path(name), project)
                    inputs = target_tree
                plan = build(target_tree, inputs)
            except Invalid as exc:
                raise HookSetError(f"the hooks of origin/main cannot be read: {exc}") from exc
            finally:
                os.close(target_fd)
    finally:
        os.close(source)
    files = {
        path: out
        for path, out in plan.files.items()
        if path.startswith(".claude/") and not path.startswith(".claude/skills/")
    }
    if ".claude/settings.json" not in files:
        raise HookSetError("origin/main has no Claude settings")
    settings = decode(files[".claude/settings.json"].blob)
    staged = Path(tempfile.mkdtemp(dir=folder))
    try:
        for path, out in files.items():
            target = staged / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(out.blob)
            target.chmod(out.mode & 0o555)
        expected = digest(staged)
        root = folder / expected
        if root.exists() and digest(root) != expected:
            shutil.rmtree(root)
        if not root.exists():
            staged.rename(root)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    # The caller has proved that no earlier Claude of this seat is left to need another set.
    for other in folder.iterdir():
        if other != root:
            shutil.rmtree(other, ignore_errors=True)
    for event, groups in settings["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                hook["command"] = _relocate(hook["command"], root, files.keys(), event)
    return {key: settings[key] for key in ("env", "hooks", "permissions") if key in settings}, root, expected


def _relocate(command: str, root: Path, known: Any, event: str) -> str:
    # A quote that covers more than the folder must stay, or the shell cannot read the command.
    moved, places = _IN_PROJECT.subn(
        lambda found: shlex.quote(str(root)) + ("" if found[1] == found[2] else '"') + "/.claude/", command
    )
    wanted = re.findall(r"\.claude/[\w./-]+", moved)
    if (
        "CLAUDE_PROJECT_DIR" in moved
        or any(path not in known for path in wanted)
        or not len(wanted) == places == command.count(".claude/")
    ):
        raise HookSetError(f"a {event} hook is not in Git or not named by $CLAUDE_PROJECT_DIR: {command}")
    return moved


def commits_in(project: Path, command: str, cwd: str) -> bool:
    """Whether a shell command names ``git commit`` for the project folder, which always stays on main."""
    if "commit" not in command:
        return False
    from lu_machinery.guardrails import worktree_containment

    # The release's write guard already follows cd, -C and wrappers. A second shell reader would disagree with it.
    shell = importlib.import_module("agents_extensions.shared.hooks.guard-primary-checkout-write")
    if not os.environ.get("CDPATH"):
        # That reader follows "cd .worktrees/..." only when it can see that CDPATH does not redirect it.
        command = f"CDPATH=\n{command}"
    for segment, folder, _ in shell._segments_with_cwd(command, cwd, inherit=True):
        words = shell._without_redirects(segment)
        name, index = shell._command_word(words)
        if not shell._is_git_binary(name):
            continue
        _, options, rest = shell._git_global_prefix(words[index + 1 :])
        if rest[:1] != ["commit"]:
            continue
        # An unknown folder raises here, and main() refuses.
        if worktree_containment.resolve_git_worktree(Path(folder), options).worktree == project.resolve():
            return True
    return False


def main() -> int:
    """PreToolUse check of a seat whose repository brings no checks of its own."""
    try:
        payload = json_depth.load(sys.stdin, max_depth=load_config_data("t3_seats.yaml")["json_depth"])
        refused = commits_in(Path(sys.argv[1]), payload["tool_input"]["command"], payload["cwd"])
    except (RuntimeError, ValueError, LookupError, TypeError, OSError, subprocess.SubprocessError) as exc:
        print(f"This commit could not be checked ({type(exc).__name__}). Name its folder with git -C.", file=sys.stderr)
        return 2
    if refused:
        print("A coordinator does not commit to main. Commit in a worktree and open a pull request.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
