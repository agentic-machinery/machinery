"""The checks of a seat's repository, read from origin/main and never from its working folder."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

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


def read(project: Path, folder: Path) -> tuple[dict[str, Any], Path, str]:
    """Render the deployed settings and scripts of origin/main into ``folder``.

    Returns the settings the seat gets, the scripts' folder and its digest.
    The deployment planner composes product and release hooks as on every host.
    """
    from lu_machinery.agent_deploy.plan import CommitInputs, Invalid, Tree, build, decode

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    commit = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--verify", "--end-of-options", PROTECTED + "^{commit}"],
        env=env, capture_output=True, text=True, check=True, timeout=30,  # not-a-parameter: bound of one local Git read
    ).stdout.strip()  # fmt: skip
    folder.mkdir(mode=0o700, exist_ok=True)
    source = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        # The planner also looks at local overrides in its target. An empty target has none.
        with tempfile.TemporaryDirectory(dir=folder) as name:
            empty = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                plan = build(Tree(empty), CommitInputs(Tree(source), commit))
            except Invalid as exc:
                raise HookSetError(f"the hooks of origin/main cannot be read: {exc}") from exc
            finally:
                os.close(empty)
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
