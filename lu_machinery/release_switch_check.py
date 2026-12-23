"""Prove that a release switch stops no running write worker (#3370).

It builds two releases of the installed package side by side in a scratch directory, admits workers on the
first, moves the release pointer and changes the host binding as an install does, and runs the hooks of
those workers between and after the two updates, in both orders. The release cut runs it on the built wheel,
so a wheel that would stop workers is not published.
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from lu_machinery import host_context
from lu_machinery.agent_runtime.agy_hook_config import CLAUDE_BASH_MODE, native_hook_command
from lu_machinery.common.git_credentials import repository_registry

_OLD, _NEW = ("1.0.0", "a" * 64), ("2.0.0", "b" * 64)
# The hooks that compare the binding in the checkout of each worker. The other hooks of a machinery worker come
# from the dispatcher. KubeDojo has no entry in the host binding, so the Git hooks of machinery do not serve it.
WORKERS = {"machinery": ("Git hooks",), "public": ("shell", "file tools", "Git hooks"),
           "kube-dojo": ("shell", "file tools")}
_WRITE_MODE = "claude-guard-primary-checkout-write"
_STEP_SECONDS = 60  # not-a-parameter: bounds one hook of this check
_GIT_ENV = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
               for key, value in (("NAME", "check"), ("EMAIL", "check.invalid"))}}
# Each guard and each tracked Git hook leaves the interpreter that it ran on in its worker's scratch.
_OBSERVE = ("import os, sys; '--run-hook' in sys.orig_argv and "
            "open(os.path.join(os.environ['LU_TASK_SCRATCH'], 'ran'), 'w').write(sys.executable)\n")
# The tracked hook validates the binding again with the exports of the delegator, as .githooks/_lib.sh does.
_TRACKED_HOOK = """#!/bin/sh
context="$("$LU_PYTHON" -I -B -m lu_machinery.host_context shell --require-checkout)" || exit 127
eval "$context"
printf %s "$LU_PYTHON" > "$LU_TASK_SCRATCH/ran"
"""
_OTHER_HOOKS = ("commit-msg", "pre-push", "post-merge", "post-checkout", "post-commit")
_Workers = dict[str, dict[str, str]]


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
    (site / "observe.pth").write_text(_OBSERVE, encoding="utf-8")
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
            "private_tools": {},
            "cto": {"workspace": str(root), "starter": str(root / "start"), "config_dir": str(root)},
            "selector_file": str(root / "selector.yaml"), "monitor_url": "http://admitted.invalid",
        }
        self.change_tool("0")
        for key in self.data["repos"]:
            self._git_hooks(key)

    def write(self) -> None:
        self.binding.touch(mode=0o600)
        self.binding.write_text(json.dumps(self.data), encoding="utf-8")

    def change_tool(self, mark: str) -> None:
        """A canary tool with other bytes: its path carries its digest, so both change (#3370)."""
        self.data["private_tools"] = {"check": {"path": str(self.root / f"tool-{mark}"), "sha256": mark * 64}}
        self.write()

    def _checkout(self, key: str, slug: str) -> Path:
        """A dispatch worktree of a primary checkout with the registered origin."""
        primary = self.root / "checkouts" / key
        worktree = primary / ".worktrees/dispatch/claude/check"
        hooks = primary / ".githooks"
        hooks.mkdir(parents=True)
        for name in ("pre-commit", *_OTHER_HOOKS):
            (hooks / name).write_text(_TRACKED_HOOK if name == "pre-commit" else "#!/bin/sh\n", encoding="utf-8")
            (hooks / name).chmod(0o700)
        for name in ("_lib.sh", "check-pytest-stamp.py", "pytest_stamp.py"):
            (hooks / name).touch()  # The installer requires them.
        for args in (("init", "--quiet", "--template="), ("remote", "add", "origin", f"https://github.com/{slug}.git"),
                     ("add", ".githooks"), ("commit", "--quiet", "-m", "base"),
                     ("worktree", "add", "--quiet", "-b", "check", str(worktree))):
            done = _run(["git", "-C", str(primary), *args], env=_GIT_ENV, cwd=self.root)
            if done.returncode:
                raise SwitchError(f"cannot build the {key} checkout: {done.stderr.strip()}")
        return worktree

    def _git_hooks(self, key: str) -> None:
        """Install the packaged Git delegators, as a host has them before the worker starts."""
        env = {"PATH": os.defpath, "HOME": str(self.root), host_context.CONTEXT_ENV: str(self.binding),
               "LU_PYTHON": str(self.python)}
        installer = Path(host_context.__file__).resolve().parent / "install_git_hooks.sh"
        done = _run(["bash", installer], env=env, cwd=self.checkouts[key])
        if done.returncode:
            raise SwitchError(f"cannot install the {key} Git hooks: {done.stderr.strip()}")

    def admit(self, name: str) -> _Workers:
        """The environments of the workers that the dispatcher admits now, one for each checkout."""
        workers = {}
        for key in WORKERS:
            scratch = self.root / f"{name}-{key}"
            scratch.mkdir(mode=0o700)
            workers[key] = env = {
                **_GIT_ENV, "HOME": str(self.root), "TMPDIR": str(scratch), "LU_TASK_SCRATCH": str(scratch),
                host_context.CONTEXT_ENV: str(self.binding), "LU_PYTHON": str(self.python),
                "LU_STATE_ROOT": self.data["state_root"], "LU_FLEET_REPO_SELECTOR_FILE": self.data["selector_file"],
                "MONITOR_API_URL": self.data["monitor_url"], "LEARN_UKRAINIAN_DISPATCH_AGENT": "claude",
                "LEARN_UKRAINIAN_DISPATCH_TASK_ID": f"{name}-{key}",
            }
            host_context.project_worker_hook_context(env)
        return workers

    def admit_without_record(self, name: str) -> _Workers:
        """Workers of a release up to 0.1.145, which wrote the same projection but recorded no admission."""
        workers = self.admit(name)
        for env in workers.values():
            record = host_context._admission_record(Path(env["LU_STATE_ROOT"]), env["LU_CODEX_HOOK_CONTEXT_SHA256"])
            record.unlink(missing_ok=True)
        return workers

    def move_pointer(self) -> None:
        replacement = self.root / "replacement"
        replacement.symlink_to(self.new)
        replacement.replace(self.pointer)

    def install_binding(self) -> None:
        self.data["runtime"].update(lu_machinery=_NEW[0], wheel_sha256=_NEW[1])
        self.change_tool("2")

    def change_settings(self) -> None:
        """Host settings that no install changes. Only a worker with a recorded admission survives this."""
        self.data.update(selector_file=str(self.root / "selector-2.yaml"), monitor_url="http://installed.invalid")
        self.write()

    def use(self, key: str, tool: str, env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], str]:
        """Run one tool of a worker through its deployed hook. Also return the interpreter the hook ran on."""
        cwd = self.checkouts[key]
        ran = Path(env["LU_TASK_SCRATCH"]) / "ran"
        ran.unlink(missing_ok=True)
        if tool == "Git hooks":
            done = _run(["git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", "commit", "--quiet",
                         "--allow-empty", "-m", "check"], env=env, cwd=cwd)
        else:
            mode, name, value = {
                "shell": (CLAUDE_BASH_MODE, "Bash", {"command": "printf ready"}),
                "file tools": (_WRITE_MODE, "Write", {"file_path": str(cwd / "note"), "content": "x"}),
            }[tool]
            payload = {"tool_name": name, "tool_input": value, "cwd": str(cwd), "hook_event_name": "PreToolUse",
                       "session_id": "check"}
            done = _run(["/bin/sh", "-c", native_hook_command(mode, python=self.python)], env=env, cwd=cwd,
                        stdin=json.dumps(payload))
        return done, ran.read_text(encoding="utf-8") if ran.exists() else ""


def _expect_kept(host: _Host, workers: _Workers, release: Path, when: str) -> list[str]:
    """Every tool of every worker still works, and its hook runs on the release that admitted the worker."""
    def check_worker(key: str) -> list[str]:
        for tool in WORKERS[key]:
            done, ran = host.use(key, tool, workers[key])
            if done.returncode:
                raise SwitchError(f"{key} worker lost its {tool} {when}: {(done.stderr or done.stdout).strip()[-400:]}")
            if ran != f"{release}/bin/python":
                raise SwitchError(f"{key} worker: {tool} left the admitted release {when}: {ran or 'no hook ran'}")
        return [f"{key}: {tool} {when}" for tool in WORKERS[key]]

    with ThreadPoolExecutor(len(workers)) as pool:
        return [line for lines in pool.map(check_worker, workers) for line in lines]


def _expect_refused(host: _Host, workers: _Workers, code: str) -> None:
    def check_worker(key: str) -> None:
        for tool in WORKERS[key]:
            done, _ = host.use(key, tool, workers[key])
            # Claude blocks a tool only on exit 2. Git reports a refusing hook with exit 1.
            if done.returncode != (1 if tool == "Git hooks" else 2) or f"HOOK-BOOTSTRAP-FAILED: [{code}]" not in done.stderr:
                raise SwitchError(f"{key} worker: {tool} did not refuse a changed projection with {code}: "
                                  f"exit {done.returncode} {done.stderr.strip()[-400:]}")

    with ThreadPoolExecutor(len(workers)) as pool:
        list(pool.map(check_worker, workers))


def _check_order(root: Path, *, pointer_first: bool) -> list[str]:
    """One install. Its two updates are separate, so a hook can start between them."""
    root.mkdir()
    host = _Host(root)
    order = "pointer first" if pointer_first else "binding first"
    earlier = host.admit_without_record("earlier")
    host.change_tool("1")
    running = host.admit("running")
    passed = _expect_kept(host, running, host.old, f"before the switch, {order}")
    first, second = (host.move_pointer, host.install_binding) if pointer_first else (host.install_binding, host.move_pointer)
    first()
    passed += _expect_kept(host, earlier, host.old, f"without a record during the switch, {order}")
    passed += _expect_kept(host, running, host.old, f"during the switch, {order}")
    second()
    passed += _expect_kept(host, earlier, host.old, f"without a record after the switch, {order}")
    host.change_settings()
    passed += _expect_kept(host, running, host.old, f"after the switch, {order}")
    passed += _expect_kept(host, host.admit("new"), host.new, f"on the new release, {order}")
    # A projection rewritten after admission is refused, also when its digest was replaced to match.
    for env in running.values():
        projection = Path(env["LU_CODEX_HOOK_CONTEXT"])
        changed = projection.read_text(encoding="utf-8").replace("admitted.invalid", "changed.invalid")
        projection.write_text(changed, encoding="utf-8")
    _expect_refused(host, running, "untrusted_context")
    for env in running.values():
        content = Path(env["LU_CODEX_HOOK_CONTEXT"]).read_bytes()
        env["LU_CODEX_HOOK_CONTEXT_SHA256"] = hashlib.sha256(content).hexdigest()
    _expect_refused(host, running, "interpreter_binding_mismatch")
    return [*passed, f"a changed projection is refused, {order}"]


def check(root: Path) -> list[str]:
    """Run both orders below ``root`` and return what passed; raise ``SwitchError`` at the first failure."""
    root = root.resolve(strict=True)
    return [line for pointer_first in (True, False)
            for line in _check_order(root / f"pointer-first-{pointer_first}", pointer_first=pointer_first)]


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
