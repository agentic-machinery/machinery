"""Protect primary checkouts from accidental writes (#3910).

Like primary_write_guard, lock removes all write bits and open restores only
owner write. The owner can always undo chmod. Keep the existing guards.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

from lu_machinery.config_layer import loader
from lu_machinery.state_paths import BATCH_STATE_DIRNAME

# Observed runtime writers (#3910). Keep generated agent policy under the
# lock even where it shares .agent with leases. Never traverse other trees.
COMMON = {".git", ".worktrees", BATCH_STATE_DIRNAME, "logs", ".pytest_cache", ".ruff_cache", ".mypy_cache",
          ".pytest_breadcrumbs"}
RUNTIME = {
    "machinery": {"agents_extensions/shared/session_streams"},
    "learn-ukrainian": {".cache", ".pids", ".runtime/api", "wiki/.state", "site/.astro",
                        "site/node_modules/.vite", "node_modules/.vitest-cache", "agents_extensions/shared/session_streams"},
    "machinery-infra": {".pids", "cto/helpers/queue", ".venv", "hramatka/engine/.cache", "hramatka/engine/.out",
                        "hramatka/app/dist", "hramatka/app/test-results"},
    "kube-dojo": {".pipeline", ".astro", ".bridge", ".pids", ".venv", "dist"},
}
ROOT_DATABASES = {".ai-agent-bridge.sqlite3", ".fleet_comms.db", "comms.sqlite3"}
POLICY = {".agent/" + name for name in (
    "agents", "plugins", "skills", "rules", "workflows", "hooks", "contracts", "prompts",
    "hooks.json", "mcp_config.json", "settings.json", "rules.json", "skills.json", "agents.json",
    "plugins.json", "AGENTS.md", "GEMINI.md",
)}
GENERATED = {".agents", ".claude", ".codex", ".cursor", ".gemini", ".deploy-state", "node_modules",
             "site/node_modules", "hramatka/app/node_modules", ".venv"}


def inventory(base: int, deadline: int) -> set[str]:
    """Read the index without refreshing it or running a checkout's fsmonitor."""
    result = subprocess.run(
        ["git", "--no-optional-locks", "--git-dir=.git", "--work-tree=.", "-c", "core.fsmonitor=false", "ls-files", "-z"],
        cwd=f"/proc/self/fd/{base}", pass_fds=(base,), env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        capture_output=True, check=True, timeout=deadline,
    )
    return set(os.fsdecode(result.stdout).split("\0")) - {""}


def sweep(root: Path, base: int, tracked: set[str], *, opening: bool, dry: bool, verbose: bool) -> bool:
    changes = 0
    unknown: set[str] = set()
    errors: list[tuple[str, str | int]] = []
    runtime = COMMON | RUNTIME[root.name]
    mixed = {".agent"}
    if dry and not opening:
        errors.extend((name, "check SQLite sidecar writer before locking") for name in sorted(
            ROOT_DATABASES.intersection(os.listdir(base))))
    if root.name == "learn-ukrainian":
        mixed.add("data")
    # Descend into shared state only for paths with tracked or deployed descendants.
    ancestors = {str(parent) for name in tracked | POLICY for parent in Path(name).parents}
    device = os.fstat(base).st_dev
    links: dict[int, list[str]] = {}

    def change(fd: int, path: str) -> None:
        nonlocal changes
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        target = mode | stat.S_IWUSR if opening else mode & ~0o222
        if mode == target:
            return
        if info.st_uid != os.geteuid() or info.st_dev != device or mode & 0o6000:
            errors.append((path, "unsafe inode"))
            return
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            # Package managers link binaries within the checkout. Touch that inode
            # only once all its names have been seen inside the protected part.
            names = links.setdefault(info.st_ino, [])
            names.append(path)
            if len(names) != info.st_nlink:
                return
            del links[info.st_ino]
        if verbose and dry:
            print(json.dumps([root.name, path, oct(mode), oct(target)]))
        if not dry:
            os.fchmod(fd, target)
        changes += 1

    def visit(directory: int, prefix: str) -> None:
        shared = prefix.split("/", 1)[0] in mixed and not any(
            prefix == item or prefix.startswith(item + "/") for item in POLICY)
        for name in os.listdir(directory):
            path = prefix + "/" + name if prefix else name
            if path in runtime or (shared and path not in ancestors and path not in tracked
                                   and path not in POLICY):
                continue
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    continue  # the containing directory protects the link itself
                is_dir = stat.S_ISDIR(info.st_mode)
                if info.st_dev != device or not (is_dir or stat.S_ISREG(info.st_mode)):
                    errors.append((path, "mount or special file"))
                    continue
                if dry and not is_dir and path not in tracked and not any(
                    path.startswith(item + "/") for item in GENERATED | POLICY
                ) and path not in POLICY and "__pycache__" not in path.split("/"):
                    unknown.add(path)
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(name, flags | (os.O_DIRECTORY if is_dir else 0), dir_fd=directory)
                try:
                    if not os.path.samestat(info, os.fstat(fd)):
                        errors.append((path, "changed during scan"))
                    elif is_dir:
                        visit(fd, path)
                    else:
                        change(fd, path)
                finally:
                    os.close(fd)
            except OSError as exc:
                errors.append((path, exc.errno or "unavailable"))
        if not shared:
            change(directory, prefix or ".")

    visit(base, "")
    errors.extend((names[0], "external hardlink") for names in links.values())
    print(json.dumps(dict(repo=root.name, operation="open" if opening else "lock", dry_run=dry,
                          changes=changes, runtime=sorted(runtime), mixed=sorted(mixed),
                          unknown_writer_paths=sorted(unknown) if dry else [], errors=errors)), flush=True)
    return not errors


def execute(roots: list[Path], action: str, command: list[str], dry: bool, verbose: bool) -> int:
    limits = loader.load_config("checkout_lock.yaml").data
    if (not isinstance(limits, dict) or set(limits) != {"inventory_s", "maintenance_s", "kill_grace_s"}
            or any(type(value) is not int or value <= 0 for value in limits.values())):
        raise ValueError("checkout_lock.yaml requires positive integer deadlines in seconds")
    with contextlib.ExitStack() as stack:
        targets = []
        for root in roots:
            if (root.name not in RUNTIME or not root.is_absolute() or root.resolve(strict=True) != root
                    or not (root / ".git").is_dir() or (root / ".git").is_symlink()):
                raise ValueError("expected a physical primary checkout with a known repository name")
            fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            # agent_deploy locks the root inode itself. Serialize wrappers on .git instead.
            git = os.open(".git", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, git)
            fcntl.flock(git, (fcntl.LOCK_SH if dry else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            if not dry and action != "open" and ROOT_DATABASES.intersection(os.listdir(fd)):
                raise ValueError("resolve root databases before locking their sidecar directory")
            targets.append((root, fd, inventory(fd, limits["inventory_s"])))

        def apply(opening: bool) -> bool:
            ok = True
            for root, fd, original_index in targets:
                tracked = original_index
                if action == "run" and not opening:
                    try:
                        tracked = inventory(fd, limits["inventory_s"])
                    except (OSError, subprocess.SubprocessError):
                        # Still lock using the pre-command list if a failed sync damaged the index.
                        print(f"{root.name}: index unavailable during relock", file=sys.stderr)
                        ok = False
                try:
                    ok &= sweep(root, fd, tracked, opening=opening, dry=dry, verbose=verbose)
                except OSError as exc:
                    print(f"{root.name}: permission sweep failed (errno {exc.errno})", file=sys.stderr)
                    ok = False
            return ok

        if action != "run" or dry:
            ok = apply(action != "lock")
            if action == "run":
                ok &= apply(False)
            return 0 if ok else 1

        # Forward ordinary service stops, then finish the lock pass before exiting.
        child = None
        stopped = 0

        def stop(signum, _frame):
            nonlocal stopped
            stopped = signum
            if child is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signum)

        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        result = 1
        try:
            if apply(True) and not stopped:
                # Bound the entire foreground job, including descendants. The
                # operator supplies argv after --, never a shell expression.
                child = subprocess.Popen(
                    ["/usr/bin/timeout", f"--kill-after={limits['kill_grace_s']}", "--",
                     str(limits["maintenance_s"]), *command],
                    start_new_session=True,
                )
                if stopped:
                    stop(stopped, None)
                result = child.wait()
                child = None
        finally:
            # Rescan: sync, deploy and rollback can replace entire directories.
            if not apply(False):
                raise ValueError("relocking failed; inspect errors and run lock again")
        return 128 + stopped if stopped else result if result >= 0 else 128 - result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lock or open the files and directories of primary checkouts.\n"
                    "Use on provisioned checkouts only. Run foreground maintenance after -- in the current cwd.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -m lu_machinery.hygiene.checkout_lock --dry-run lock /work/machinery
  .venv/bin/python -m lu_machinery.hygiene.checkout_lock run /work/machinery -- git -C /work/machinery pull --ff-only
  .venv/bin/python -m lu_machinery.hygiene.checkout_lock open /work/machinery /work/learn-ukrainian
Outputs: JSON counts, runtime exceptions and unclassified files (possible writers, not process history).
Changes permissions unless --dry-run. Provision writable runtime directories before locking.
Run uses coreutils timeout with the deadlines in checkout_lock.yaml.
Exit codes: 0 success, 1 incomplete operation, 2 usage, 124 timeout, otherwise child status after relocking.
Related: #3910, primary_write_guard. A killed wrapper or power loss requires running lock again.""")
    parser.add_argument("--dry-run", action="store_true", help="Report only, no command or chmod (default: apply)")
    parser.add_argument("--verbose", action="store_true", help="List each dry-run mode change (default: summary)")
    parser.add_argument("action", choices=("lock", "open", "run"), help="Remove write, restore owner write, or open/run/relock")
    parser.add_argument("roots", nargs="+", type=Path, help="Absolute primary paths named " + ", ".join(RUNTIME))
    args = list(sys.argv[1:] if argv is None else argv)
    split = args.index("--") if "--" in args else len(args)
    options = parser.parse_args(args[:split])
    command = args[split + 1:]
    if (options.action == "run") != bool(command):
        parser.error("only run requires a command after --")
    try:
        return execute(options.roots, options.action, command, options.dry_run, options.verbose)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc) if isinstance(exc, ValueError) else f"checkout operation failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
