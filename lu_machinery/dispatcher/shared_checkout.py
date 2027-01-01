"""Reflink-backed shared worktree checkout with a per-repository clean seed (#2742)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.git_durability import preserve_git_durability_env

LOGGER = logging.getLogger(__name__)
_FICLONE = 0x40049409  # Linux <linux/fs.h> _IOW(0x94, 9, int)
_GEN_RE = re.compile(r"[0-9a-f]{16,32}")
_CP_REFLINK = "--reflink=always"
_JSON_DEPTH = 4  # not-a-parameter: flat seed metadata object
_LOCK_POLL_S = 0.05  # not-a-parameter: flock has no timeout of its own, so this is its poll step
SEED_MAX_AGE_S = 24 * 3600.0  # not-a-parameter: internal seed renewal cadence, no maintained setting (#2742)


class SharedCheckoutError(RuntimeError):
    """Reflink checkout fault; callers remove the attempt and fall back once to plain Git."""


def supports_reflink(directory: Path) -> bool:
    """True iff the filesystem holding ``directory`` supports ``FICLONE`` reflinks."""
    try:
        with tempfile.TemporaryFile(dir=directory) as src, tempfile.TemporaryFile(dir=directory) as dst:
            src.write(b"x")
            src.flush()
            fcntl.ioctl(dst.fileno(), _FICLONE, src.fileno())
        return True
    except OSError:
        return False


def can_share(seed_root: Path, target_parent: Path) -> bool:
    """True when ``target_parent`` supports reflinks and shares a filesystem with ``seed_root``."""
    if not supports_reflink(target_parent) or seed_root.is_symlink():
        return False
    try:
        seed_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return os.stat(seed_root).st_dev == os.stat(target_parent).st_dev
    except OSError:
        return False


def _git_raw(args: list[str], *, timeout: float, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    run_env = preserve_git_durability_env(
        {**sanitized_git_env(strip_config_injection=True), "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    )
    try:
        return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["git", "--no-lazy-fetch", "--no-replace-objects", *args],
            capture_output=True, check=False, stdin=subprocess.DEVNULL, env=run_env, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SharedCheckoutError(f"git_{type(exc).__name__}") from exc


def _seed_clean(git_dir: Path, gen_dir: Path, commit: str, timeout: float) -> bool:
    tree, index = gen_dir / "tree", gen_dir / "index"
    if (not is_commit_id(commit) or tree.is_symlink() or not tree.is_dir()
            or index.is_symlink() or not index.is_file() or os.path.lexists(tree / ".git")):
        return False
    if _git_raw([f"--git-dir={git_dir}", "cat-file", "-t", commit], timeout=timeout).stdout != b"commit\n":
        return False
    base = ["-c", "core.sparseCheckout=false", f"--git-dir={git_dir}", f"--work-tree={tree}"]
    env = {"GIT_INDEX_FILE": str(index)}
    return (
        _git_raw([*base, "diff-index", "--cached", "--quiet", commit], timeout=timeout, env=env).returncode == 0
        and _git_raw([*base, "diff-files", "--quiet"], timeout=timeout, env=env).returncode == 0
        and (others := _git_raw([*base, "ls-files", "--others", "-z"], timeout=timeout, env=env)).returncode == 0
        and others.stdout == b""
    )


def _open_generation(git_dir: Path, gens_dir: Path, meta_path: Path, timeout: float) -> tuple[int, Path, str, float] | None:
    try:
        with os.fdopen(os.open(meta_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "r", encoding="utf-8") as fh:
            doc = json_depth.loads(fh.read(), max_depth=_JSON_DEPTH)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    gen, commit, created = doc.get("generation"), doc.get("commit"), doc.get("created_at")
    if (not isinstance(gen, str) or not _GEN_RE.fullmatch(gen) or not is_commit_id(commit)
            or isinstance(created, bool) or not isinstance(created, int | float) or not math.isfinite(created)):
        return None
    gen_dir = gens_dir / gen
    try:
        fd = os.open(gen_dir / "use.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        if _seed_clean(git_dir, gen_dir, commit, timeout):
            return fd, gen_dir / "tree", commit, float(created)
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def _build_and_publish(git_dir: Path, gens_dir: Path, meta_path: Path, commit: str, timeout: float) -> None:
    if not is_commit_id(commit):
        raise SharedCheckoutError("invalid_commit")
    staging = gens_dir / f".staging-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    tree, index = staging / "tree", staging / "index"
    tree.mkdir(parents=True)
    os.close(os.open(staging / "use.lock", os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC, 0o600))
    base, env = ["-c", "core.sparseCheckout=false", f"--git-dir={git_dir}", f"--work-tree={tree}"], {"GIT_INDEX_FILE": str(index)}
    gen_id = uuid.uuid4().hex[:16]
    gen_dir = gens_dir / gen_id
    published = False
    try:
        for cmd in (["read-tree", commit], ["checkout-index", "-a", "-f"], ["update-index", "-q", "--refresh"]):
            if _git_raw([*base, *cmd], timeout=timeout, env=env).returncode != 0:
                raise SharedCheckoutError(f"seed_{cmd[0]}_failed")
        tmp_meta = staging / ".current.tmp"
        with os.fdopen(os.open(tmp_meta, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "wb") as fh:
            fh.write(json.dumps({"generation": gen_id, "commit": commit, "created_at": time.time()}).encode())
            fh.flush()
            os.fsync(fh.fileno())
        os.rename(staging, gen_dir)
        os.replace(gen_dir / ".current.tmp", meta_path)
        published = True
    except BaseException:
        if not published and gen_dir.exists():
            with suppress(OSError):
                os.rename(gen_dir, staging)
        shutil.rmtree(staging, ignore_errors=True)
        raise
    for entry in os.listdir(gens_dir):
        if entry == gen_id:
            continue
        candidate = gens_dir / entry
        if entry.startswith(".staging-"):
            shutil.rmtree(candidate, ignore_errors=True)
        else:
            with (
                suppress(OSError),
                os.fdopen(os.open(candidate / "use.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as lk,
                suppress(BlockingIOError),
            ):
                fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                reclaim = gens_dir / f".staging-reclaim-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                os.rename(candidate, reclaim)
                shutil.rmtree(reclaim, ignore_errors=True)


def _lock_ex_until(fd: int, deadline: float) -> bool:
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            # nosemgrep: python.lang.best-practice.arbitrary-sleep
            time.sleep(_LOCK_POLL_S)


@contextmanager
def acquire_seed(
    repo: Path, seed_root: Path, target_sha: str, *, timeout: float, max_age_s: float = SEED_MAX_AGE_S,
) -> Iterator[tuple[Path, str]]:
    """Yield ``(seed_tree, seed_sha)`` under a shared generation lock, building or renewing as needed."""
    done = _git_raw(["-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=timeout)
    if done.returncode != 0:
        raise SharedCheckoutError("git_common_dir_failed")
    git_dir = Path(os.fsdecode(done.stdout).strip())
    repo_dir = seed_root / hashlib.sha256(str(git_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    gens_dir, meta_path = repo_dir / "generations", repo_dir / "current.json"
    gens_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    opened = _open_generation(git_dir, gens_dir, meta_path, timeout)
    if opened is None or (time.time() - opened[3]) > max_age_s:
        try:
            with os.fdopen(os.open(repo_dir / "renew.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600), "rb") as rl:
                if _lock_ex_until(rl.fileno(), time.monotonic() + (0.0 if opened is not None else timeout)):
                    if opened is not None:
                        os.close(opened[0])
                        opened = None
                    opened = _open_generation(git_dir, gens_dir, meta_path, timeout)
                    if opened is None or (time.time() - opened[3]) > max_age_s:
                        if opened is not None:
                            os.close(opened[0])
                            opened = None
                        _build_and_publish(git_dir, gens_dir, meta_path, target_sha, timeout)
                        opened = _open_generation(git_dir, gens_dir, meta_path, timeout)
                elif opened is None:
                    raise SharedCheckoutError("seed_lock_timeout")
        except BaseException:
            if opened is not None:
                with suppress(OSError):
                    os.close(opened[0])
            raise
    if opened is None:
        raise SharedCheckoutError("seed_unavailable")
    fd, tree, commit, _ = opened
    try:
        yield tree, commit
    finally:
        os.close(fd)


def clone_tree(seed_tree: Path, target: Path, *, timeout: float) -> None:
    """Copy ``seed_tree`` into ``target`` using reflink block cloning."""
    try:
        done = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["cp", "-a", _CP_REFLINK, "--", f"{seed_tree}/.", f"{target}/"],
            capture_output=True, check=False, stdin=subprocess.DEVNULL, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SharedCheckoutError(f"cp_{type(exc).__name__}") from exc
    if done.returncode != 0:
        raise SharedCheckoutError(f"cp_exit_{done.returncode}")


def cleanup_worktree_attempt(repo: Path, path: Path, *, timeout: float, delete_branch: str | None = None) -> None:
    """Best-effort removal of a partial worktree attempt and its newly created branch, if any."""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        with suppress(OSError):
            path.unlink()
    else:
        shutil.rmtree(path, ignore_errors=True)
    with suppress(SharedCheckoutError):
        _git_raw(["-C", str(repo), "worktree", "prune"], timeout=timeout)
        if delete_branch is not None:
            _git_raw(["-C", str(repo), "branch", "-D", delete_branch], timeout=timeout)


_FALLBACK_ERRORS: tuple[type[Exception], ...] = (SharedCheckoutError, OSError, subprocess.SubprocessError, ValueError, RuntimeError)


def _ensure_same_gitattributes(repo: Path, seed_sha: str, target_sha: str, *, timeout: float) -> None:
    if seed_sha == target_sha:
        return
    done = _git_raw(
        ["-C", str(repo), "diff-tree", "-r", "--quiet", seed_sha, target_sha, "--", ".gitattributes", ":(glob)**/.gitattributes"],
        timeout=timeout,
    )
    if done.returncode != 0:
        raise SharedCheckoutError("gitattributes_changed" if done.returncode == 1 else f"gitattributes_exit_{done.returncode}")


def _verify_checkout_clean(worktree: Path, *, timeout: float) -> None:
    done = _git_raw(
        ["-C", str(worktree), "status", "--porcelain", "--untracked-files=normal", "--ignored"],
        timeout=timeout,
    )
    if done.returncode != 0:
        raise SharedCheckoutError(f"status_exit_{done.returncode}")
    if done.stdout:
        raise SharedCheckoutError("checkout_dirty")


@contextmanager
def acquire_placed_seed(
    primary: Path, seed_root: Path, head: str, *,
    timeout: float, fallback_errors: tuple[type[Exception], ...] = (),
) -> Iterator[tuple[Path, str] | None]:
    """Acquire and verify a seed outside the host lock; yield ``None`` after one warning on any fault."""
    catch = _FALLBACK_ERRORS + fallback_errors
    with ExitStack() as stack:
        seed: tuple[Path, str] | None = None
        try:
            seed_tree, seed_sha = stack.enter_context(acquire_seed(primary, seed_root, head, timeout=timeout))
            _ensure_same_gitattributes(primary, seed_sha, head, timeout=timeout)
            seed = (seed_tree, seed_sha)
        except catch as exc:
            stack.close()
            LOGGER.warning("shared checkout fallback: %s", exc if isinstance(exc, SharedCheckoutError) else type(exc).__name__)
        yield seed


def finish_placed_checkout(
    primary: Path, checkout: Path, branch: str, head: str, *,
    seed: tuple[Path, str] | None, timeout: float,
    run_git: Callable[..., subprocess.CompletedProcess[bytes]],
    fallback_errors: tuple[type[Exception], ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    """Create a placed run checkout from an acquired seed, falling back once to plain Git on any fault."""
    partial = checkout.with_name(f"{checkout.name}.partial")
    if os.path.lexists(partial):
        cleanup_worktree_attempt(primary, partial, timeout=timeout)
    if seed is None:
        return run_git(primary, "worktree", "add", "-B", branch, str(checkout), head, timeout=timeout)
    seed_tree, seed_sha = seed
    started = False
    catch = _FALLBACK_ERRORS + fallback_errors
    try:
        added = run_git(primary, "worktree", "add", "--no-checkout", "--detach", str(partial), seed_sha, timeout=timeout)
        if added.returncode != 0:
            raise SharedCheckoutError(f"worktree_add_exit_{added.returncode}")
        started = True
        clone_tree(seed_tree, partial, timeout=timeout)
        for step, where, args in (
            ("reset", partial, ("reset", "--mixed", seed_sha)),
            ("checkout", partial, ("-c", f"core.hooksPath={os.devnull}", "checkout", "-B", branch, head)),
        ):
            done = run_git(where, *args, timeout=timeout)
            if done.returncode != 0:
                raise SharedCheckoutError(f"git_{step}_exit_{done.returncode}")
        _verify_checkout_clean(partial, timeout=timeout)
        done = run_git(primary, "worktree", "move", str(partial), str(checkout), timeout=timeout)
        if done.returncode != 0:
            raise SharedCheckoutError(f"git_worktree_exit_{done.returncode}")
        return done
    except catch as exc:
        LOGGER.warning("shared checkout fallback: %s", exc if isinstance(exc, SharedCheckoutError) else type(exc).__name__)
        if started or os.path.lexists(partial):
            cleanup_worktree_attempt(primary, partial, timeout=timeout)
        return run_git(primary, "worktree", "add", "-B", branch, str(checkout), head, timeout=timeout)


def try_shared_worktree(
    repo: Path, path: Path, branch: str, sha: str, *,
    seed_root: Path, timeout: float, run_git: Callable[..., Any],
    repo_lock: Callable[[], AbstractContextManager[None]],
    ensure_config: Callable[[], None], apply_sparse: Callable[[], None],
) -> bool:
    """Populate a worktree via reflink seed; return False on unsupported FS or error after cleanup."""
    if not can_share(seed_root, path.parent):
        return False
    added = False
    try:
        target_sha = run_git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
        with acquire_seed(repo, seed_root, target_sha, timeout=timeout) as (seed_tree, seed_sha):
            _ensure_same_gitattributes(repo, seed_sha, target_sha, timeout=timeout)
            with repo_lock():
                ensure_config()
                run_git(repo, "worktree", "add", "--no-checkout", "--no-track", "-b", branch, str(path), seed_sha)
                added = True
            clone_tree(seed_tree, path, timeout=timeout)
        run_git(path, "reset", "--mixed", seed_sha)
        apply_sparse()
        run_git(path, "-c", f"core.hooksPath={os.devnull}", "checkout", "--no-track", "-B", branch, target_sha)
        _verify_checkout_clean(path, timeout=timeout)
        return True
    except _FALLBACK_ERRORS as exc:
        LOGGER.warning("shared checkout fallback: %s", exc if isinstance(exc, SharedCheckoutError) else type(exc).__name__)
        if added:
            with repo_lock():
                cleanup_worktree_attempt(repo, path, timeout=timeout, delete_branch=branch)
        return False
