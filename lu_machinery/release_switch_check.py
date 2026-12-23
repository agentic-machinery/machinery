"""Prove that a release switch stops no running write worker (#3370).

It builds two releases of the installed package side by side in a scratch directory, admits workers on the
first, moves the release pointer and changes the host binding as an install does, and then runs the hooks of
those workers again. The release cut runs it on the built wheel, so a wheel that would stop workers is not published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import tempfile
import venv
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from lu_machinery import host_context
from lu_machinery.agent_runtime.agy_hook_config import CLAUDE_BASH_MODE, native_hook_command
from lu_machinery.common.git_credentials import repository_registry

_OLD, _NEW = ("1.0.0", "a" * 64), ("2.0.0", "b" * 64)
# The checkout of each worker and whether its tools pass hooks that the checkout deploys. The hooks of a
# machinery worker come from the dispatcher, so there only Git hooks compare the binding. KubeDojo has no
# entry in the host binding.
WORKERS = {"machinery": False, "public": True, "kube-dojo": True}
_WRITE_MODE = "claude-guard-primary-checkout-write"
_STEP_SECONDS = 60  # not-a-parameter: bounds one hook of this check
_GIT_ENV = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
               for key, value in (("NAME", "check"), ("EMAIL", "check.invalid"))}}


class SwitchError(Exception):
    """A worker was stopped, or a changed projection was accepted."""


def _run(argv: Sequence[str | Path], *, env: dict[str, str], cwd: Path, stdin: str = "") -> subprocess.CompletedProcess[str]:
    # Callers pass this module's constant commands with paths below its own scratch directory, without a shell.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    return subprocess.run(list(argv), env=env, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=_STEP_SECONDS,
                          check=False)


def _release(root: Path, version: str, digest: str) -> Path:
    """One published release: a real virtual environment whose package is the one under test."""
    release = root / "releases" / f"{version}-{digest[:12]}"
    venv.EnvBuilder(symlinks=True).create(release)
    (site,) = release.glob("lib/python*/site-packages")
    package = Path(host_context.__file__).resolve().parent
    for name in ("lu_machinery", "agents_extensions"):
        (site / name).symlink_to(package.parent / name, target_is_directory=True)
    (site / "dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n", encoding="utf-8")
    metadata = site / f"lu_machinery-{version}.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(f"Name: lu-machinery\nVersion: {version}\n", encoding="utf-8")
    return release


class _Host:
    """A host with its checkouts, releases, release pointer and binding below one scratch directory."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.old, self.new = (_release(root, *release) for release in (_OLD, _NEW))
        self.pointer = root / "current"
        self.pointer.symlink_to(self.old)
        self.python = self.pointer / "bin/python"
        self.binding = root / "host.v1.json"
        (root / "state").mkdir(mode=0o700)
        registry = repository_registry(host_context.REGISTRY_PATH)
        self.checkouts = {key: self._checkout(key, registry[key]["github"]) for key in WORKERS}
        self.data: dict[str, Any] = {
            "schema": host_context.SCHEMA, "state_root": str(root / "state"),
            "runtime": {"python": str(self.python), "lu_machinery": _OLD[0], "wheel_sha256": _OLD[1]},
            "repos": {key: str(root / "checkouts" / key) for key in ("machinery", "public")},
            "products": {"public": {"repo": "public", "python": str(self.python)}}, "default_product": "public",
            "private_tools": {"check": {"path": str(root / "tool-a"), "sha256": "a" * 64}},
            "cto": {"workspace": str(root), "starter": str(root / "start"), "config_dir": str(root)},
            "selector_file": str(root / "selector.yaml"), "monitor_url": "http://admitted.invalid",
        }
        self.write()

    def write(self) -> None:
        self.binding.write_text(json.dumps(self.data), encoding="utf-8")

    def _checkout(self, key: str, slug: str) -> Path:
        """A dispatch worktree of a primary checkout with the registered origin."""
        primary = self.root / "checkouts" / key
        worktree = primary / ".worktrees/dispatch/claude/check"
        primary.mkdir(parents=True)
        for args in (("init", "--quiet", "--template="), ("remote", "add", "origin", f"https://github.com/{slug}.git"),
                     ("commit", "--quiet", "--allow-empty", "-m", "base"),
                     ("worktree", "add", "--quiet", "-b", "check", str(worktree))):
            done = _run(["git", "-C", str(primary), *args], env=_GIT_ENV, cwd=self.root)
            if done.returncode:
                raise SwitchError(f"cannot build the {key} checkout: {done.stderr.strip()}")
        return worktree

    def admit(self, key: str, name: str) -> dict[str, str]:
        """The environment of a worker that the dispatcher admits now."""
        scratch = self.root / f"{name}-{key}"
        scratch.mkdir(mode=0o700)
        env = {
            "PATH": os.defpath, "HOME": str(self.root), "TMPDIR": str(scratch), "LU_TASK_SCRATCH": str(scratch),
            host_context.CONTEXT_ENV: str(self.binding), "LU_PYTHON": str(self.python),
            "LU_STATE_ROOT": self.data["state_root"], "LU_FLEET_REPO_SELECTOR_FILE": self.data["selector_file"],
            "MONITOR_API_URL": self.data["monitor_url"], "LEARN_UKRAINIAN_DISPATCH_AGENT": "claude",
            "LEARN_UKRAINIAN_DISPATCH_TASK_ID": f"{name}-{key}",
        }
        host_context.project_worker_hook_context(env)
        return env

    def switch(self) -> None:
        """What an install does: a new pointer target and binding, here with changed host settings as well."""
        replacement = self.root / "replacement"
        replacement.symlink_to(self.new)
        replacement.replace(self.pointer)
        self.data["runtime"].update(lu_machinery=_NEW[0], wheel_sha256=_NEW[1])
        self.data.update(private_tools={"check": {"path": str(self.root / "tool-b"), "sha256": "b" * 64}},
                         selector_file=str(self.root / "selector-2.yaml"), monitor_url="http://installed.invalid")
        self.write()

    def tools(self, key: str, env: dict[str, str]) -> dict[str, subprocess.CompletedProcess[str]]:
        """Every hook that decides over the shell, the file tools and the Git commands of this worker."""
        cwd = self.checkouts[key]
        done = {}
        if WORKERS[key]:
            for name, mode, tool, value in (
                ("shell", CLAUDE_BASH_MODE, "Bash", {"command": "printf ready"}),
                ("file tools", _WRITE_MODE, "Write", {"file_path": str(cwd / "note"), "content": "x"}),
            ):
                payload = {"tool_name": tool, "tool_input": value, "cwd": str(cwd), "hook_event_name": "PreToolUse",
                           "session_id": "check"}
                command = native_hook_command(mode, python=self.python)
                done[name] = _run(["/bin/sh", "-c", command], env=env, cwd=cwd, stdin=json.dumps(payload))
        git_hook = [str(self.python), "-I", "-B", "-m", "lu_machinery.host_context", "shell"]
        if key in self.data["repos"]:
            git_hook.append("--require-checkout")
        done["Git hooks"] = _run(git_hook, env=env, cwd=cwd)
        return done


def _expect(host: _Host, key: str, env: dict[str, str], release: Path, when: str) -> list[str]:
    passed = []
    for name, done in host.tools(key, env).items():
        if done.returncode:
            raise SwitchError(f"{key} worker lost its {name} {when}: {(done.stderr or done.stdout).strip()[-400:]}")
        if name == "Git hooks" and f"export LU_PYTHON={release}/bin/python\n" not in done.stdout:
            raise SwitchError(f"{key} worker left its admitted release {when}")
        passed.append(f"{key}: {name} {when}")
    return passed


def check(root: Path) -> list[str]:
    """Run the switch below ``root`` and return what passed; raise ``SwitchError`` at the first failure."""
    host = _Host(root.resolve(strict=True))
    running = {key: host.admit(key, "running") for key in WORKERS}
    passed = [line for key, env in running.items() for line in _expect(host, key, env, host.old, "before the switch")]
    host.switch()
    for key, env in running.items():
        passed += _expect(host, key, env, host.old, "after the switch")
        passed += _expect(host, key, host.admit(key, "new"), host.new, "on the new release")
    for key, env in running.items():
        # A projection rewritten after admission is refused, also when its digest was replaced to match.
        projection = Path(env["LU_CODEX_HOOK_CONTEXT"])
        changed = projection.read_text(encoding="utf-8").replace("admitted.invalid", "changed.invalid")
        projection.write_text(changed, encoding="utf-8")
        digest = hashlib.sha256(projection.read_bytes()).hexdigest()
        for forged in (env, {**env, "LU_CODEX_HOOK_CONTEXT_SHA256": digest}):
            for name, done in host.tools(key, forged).items():
                if done.returncode != 2 or "HOOK-BOOTSTRAP-FAILED" not in done.stderr:
                    raise SwitchError(f"{key} worker kept its {name} with a changed projection")
        passed.append(f"{key}: a changed projection is refused")
    return passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Prove that a release switch takes no tool away from a running write worker.\n"
            "Run it on a wheel before the release counts as certified. It is no check of the live host."
        ),
        epilog=(
            "Examples:\n"
            "  <release venv>/bin/python -I -m lu_machinery.release_switch_check\n"
            "Outputs: one line for each proof on stdout. It writes only to a temporary directory and removes it.\n"
            "Exit codes: 0 no worker was stopped, 1 a worker was stopped or a changed binding was accepted,\n"
            "  2 CLI syntax error.\n"
            "Related: docs/release.md, lu_machinery/host_context.py, #3370."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="release-switch-") as scratch:
        try:
            passed = check(Path(scratch))
        except (SwitchError, host_context.HostContextError, OSError, subprocess.TimeoutExpired) as error:
            print(f"RELEASE_SWITCH_FAILED {error}", file=sys.stderr)
            return 1
    print("\n".join([*passed, "RELEASE_SWITCH_OK"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
