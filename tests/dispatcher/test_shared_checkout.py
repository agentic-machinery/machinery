"""Reflink shared worktree checkouts: parity, fault handling, concurrency, ext4 invariance, isolation (#2742).

Defect classes covered:
- AC-01: shared checkout diverges from plain Git in file list, modes, links, contents, status, or sparse rules.
- AC-02: missing reflink support, dirty/missing seed, mid-checkout stop after copy, or concurrent starts/renewals
  corrupt a checkout, leak ignored/dirty files, hang, or fail instead of falling back cleanly.
- AC-03: ext4 hosts run extra Git commands or create seed directories when reflink is unsupported.
- AC-02 also: a renewal stopped by a kill leaves an old seed or a metadata file for ever; changed ``.gitattributes``,
  a seed changed during the copy, a repository hook, or withheld files reach a job's checkout.
- AC-04: editing a shared checkout mutates the seed or another checkout created from the same seed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.dispatcher import git as dispatch_git
from lu_machinery.dispatcher import hands_serve as hs
from lu_machinery.dispatcher import placement_base as pl
from lu_machinery.dispatcher import shared_checkout as sc

WHEEL = "a" * 64
ORIGIN = "https://example.invalid/org/repo.git"


def _run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True, env=env, timeout=30)


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int | None, bytes | str | None]]:
    """Capture every non-.git entry's kind, permission bits, and content or symlink target."""
    out: dict[str, tuple[str, int | None, bytes | str | None]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        rel_dir = Path(dirpath).relative_to(root)
        for name in dirnames:
            p = Path(dirpath) / name
            st = p.lstat()
            out[(rel_dir / name).as_posix()] = ("dir", stat.S_IMODE(st.st_mode), None)
        for name in sorted(filenames):
            if rel_dir == Path(".") and name == ".git":
                continue
            p = Path(dirpath) / name
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                out[(rel_dir / name).as_posix()] = ("link", None, os.readlink(p))
            else:
                out[(rel_dir / name).as_posix()] = ("file", stat.S_IMODE(st.st_mode), p.read_bytes())
    return out


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str, str, Path]:
    """Build a two-commit repo covering modes, symlinks, dotfiles, D/F swaps, sparse dirs, and ignored files."""
    repo = tmp_path / "primary"
    repo.mkdir()
    _run_git(repo, "init", "-q", "-b", "main")
    _run_git(repo, "config", "user.name", "Fixture")
    _run_git(repo, "config", "user.email", "fixture@example.invalid")
    _run_git(repo, "remote", "add", "origin", ORIGIN)

    hook_log = tmp_path / "post-checkout.log"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho \"$1 $2 $3\" >> '{hook_log}'\n", encoding="utf-8")
    os.chmod(hook, 0o700)

    (repo / ".gitignore").write_text("*.ignored\ndata/\n.worktrees/\n", encoding="utf-8")
    (repo / ".hidden").write_text("dot-v1\n", encoding="utf-8")
    (repo / "keep.txt").write_text("unchanged-content\n", encoding="utf-8")
    (repo / "change.txt").write_text("version-1\n", encoding="utf-8")
    (repo / "remove.txt").write_text("removed-in-c2\n", encoding="utf-8")
    (repo / "df_swap").write_text("was-a-file\n", encoding="utf-8")
    (repo / "mode_flip.sh").write_text("#!/bin/sh\necho flip\n", encoding="utf-8")
    (repo / "sym_flip").write_text("was-regular\n", encoding="utf-8")
    (repo / "withheld.txt").write_text("withheld-secret\n", encoding="utf-8")
    (repo / "sub").mkdir()
    (repo / "sub" / "exec.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(repo / "sub" / "exec.sh", 0o700)
    (repo / "sub" / "rel_link").symlink_to("../keep.txt")
    (repo / "curriculum").mkdir()
    (repo / "curriculum" / "a.md").write_text("curr-a-v1\n", encoding="utf-8")
    (repo / "curriculum" / "drop.md").write_text("curr-drop\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "c1")
    c1 = _run_git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / "change.txt").write_text("version-2\n", encoding="utf-8")
    (repo / "remove.txt").unlink()
    (repo / "added.txt").write_text("added-in-c2\n", encoding="utf-8")
    (repo / "df_swap").unlink()
    (repo / "df_swap").mkdir()
    (repo / "df_swap" / "nested.txt").write_text("now-a-dir\n", encoding="utf-8")
    os.chmod(repo / "mode_flip.sh", 0o700)
    (repo / "sym_flip").unlink()
    (repo / "sym_flip").symlink_to("keep.txt")
    (repo / "curriculum" / "a.md").write_text("curr-a-v2\n", encoding="utf-8")
    (repo / "curriculum" / "drop.md").unlink()
    (repo / "curriculum" / "new.md").write_text("curr-new\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "c2")
    c2 = _run_git(repo, "rev-parse", "HEAD").stdout.strip()

    # Ignored/private files in primary must never enter any seed or job checkout.
    (repo / "private.ignored").write_text("login-token\n", encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "sources.db").write_text("sqlite-bytes\n", encoding="utf-8")
    return repo, c1, c2, hook_log


def _disable_reflink(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the plain Git way on every file system, also where the test folder is on XFS."""
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: False)


def _enable_simulated_reflink(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the full shared-checkout path on ext4 CI runners using ``cp -a --reflink=auto``."""
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: True)
    monkeypatch.setattr(sc, "_CP_REFLINK", "--reflink=auto")


def _make_host(tmp_path: Path, primary: Path, name: str = "state") -> hs.Host:
    state = tmp_path / name
    state.mkdir(mode=0o700, exist_ok=True)
    settings_path = tmp_path / f"{name}.json"
    settings = hs.ServeSettings(server="peer-a", state_root=state, wheel_sha256=WHEEL, repositories={ORIGIN: primary})
    return hs.Host(settings, settings_path)


def _seed_repo_dir(seed_root: Path, repo: Path) -> Path:
    git_dir = Path(_run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
    return seed_root / hashlib.sha256(str(git_dir.resolve()).encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------------------------- AC-01


def test_full_checkout_matches_plain_git_for_hands_serve_and_create_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-01: full checkouts made via shared seed match plain Git byte-for-byte and keep unchanged inodes."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)

    _disable_reflink(monkeypatch)
    host_plain = _make_host(tmp_path, repo, "state-plain")
    nonce_p = "1" * 32
    h_p = pl.run_hash("t-plain", nonce_p)
    host_plain.prepare(h_p, "t-plain", nonce_p, {"branch": "placed/plain", "origin_url": ORIGIN, "head": c2, "base": c1})
    placed_plain = host_plain.run_dir(h_p) / "checkout"

    wt_plain = repo / ".worktrees" / "dispatch" / "codex" / "full-plain"
    dispatch_git.create_worktree(repo, wt_plain, "codex/full-plain", c2, full_checkout=True)

    # Shared checkouts: seed built at c1, then checkouts at c1 (same) and c2 (changed).
    _enable_simulated_reflink(monkeypatch)
    inodes_after_clone: dict[str, tuple[int, int]] = {}
    real_clone = sc.clone_tree

    def record_clone(seed_tree: Path, target: Path, *, timeout: float) -> None:
        real_clone(seed_tree, target, timeout=timeout)
        # Sentinel mtime: unchanged files must keep both inode and mtime across reset --mixed + checkout
        # (git reset --hard rewrites every file and replaces this mtime, breaking reflinks on XFS).
        for rel in ("keep.txt", "sub/exec.sh"):
            os.utime(target / rel, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            st = (target / rel).lstat()
            inodes_after_clone[rel] = (st.st_ino, st.st_mtime_ns)

    monkeypatch.setattr(sc, "clone_tree", record_clone)
    host_shared = _make_host(tmp_path, repo, "state-shared")
    # Seed at c1 via first prepare, then prepare c2 from that c1 seed.
    nonce_s1, nonce_s2 = "2" * 32, "3" * 32
    h_s1, h_s2 = pl.run_hash("t-s1", nonce_s1), pl.run_hash("t-s2", nonce_s2)
    host_shared.prepare(h_s1, "t-s1", nonce_s1, {"branch": "placed/s1", "origin_url": ORIGIN, "head": c1, "base": c1})
    inodes_after_clone.clear()
    host_shared.prepare(h_s2, "t-s2", nonce_s2, {"branch": "placed/s2", "origin_url": ORIGIN, "head": c2, "base": c1})
    placed_shared = host_shared.run_dir(h_s2) / "checkout"

    assert _snapshot_tree(placed_shared) == _snapshot_tree(placed_plain)
    assert _run_git(placed_shared, "status", "--porcelain", "--ignored").stdout == ""
    assert _run_git(placed_shared, "rev-parse", "HEAD").stdout.strip() == c2
    assert _run_git(placed_shared, "symbolic-ref", "--short", "HEAD").stdout.strip() == "placed/s2"
    assert not (placed_shared / "private.ignored").exists()
    assert not (placed_shared / "data").exists()
    assert ((placed_shared / "keep.txt").lstat().st_ino, (placed_shared / "keep.txt").lstat().st_mtime_ns) == inodes_after_clone["keep.txt"]
    assert ((placed_shared / "sub" / "exec.sh").lstat().st_ino, (placed_shared / "sub" / "exec.sh").lstat().st_mtime_ns) == inodes_after_clone["sub/exec.sh"]

    # create_worktree full checkout: build seed at c1, then create c2 worktree.
    wt_seed = repo / ".worktrees" / "dispatch" / "codex" / "full-seed"
    dispatch_git.create_worktree(repo, wt_seed, "codex/full-seed", c1, full_checkout=True)
    inodes_after_clone.clear()
    wt_shared = repo / ".worktrees" / "dispatch" / "codex" / "full-shared"
    dispatch_git.create_worktree(repo, wt_shared, "codex/full-shared", c2, full_checkout=True)

    assert _snapshot_tree(wt_shared) == _snapshot_tree(wt_plain)
    assert _run_git(wt_shared, "status", "--porcelain", "--ignored").stdout == ""
    assert _run_git(wt_shared, "rev-parse", "HEAD").stdout.strip() == c2
    assert _run_git(wt_shared, "symbolic-ref", "--short", "HEAD").stdout.strip() == "codex/full-shared"
    assert _run_git(wt_shared, "config", "--worktree", "--list", check=False).stdout == _run_git(
        wt_plain, "config", "--worktree", "--list", check=False
    ).stdout
    assert ((wt_shared / "keep.txt").lstat().st_ino, (wt_shared / "keep.txt").lstat().st_mtime_ns) == inodes_after_clone["keep.txt"]
    assert ((wt_shared / "sub" / "exec.sh").lstat().st_ino, (wt_shared / "sub" / "exec.sh").lstat().st_mtime_ns) == inodes_after_clone["sub/exec.sh"]

    # Ref name (e.g. "main") instead of a 40-hex commit SHA works through shared checkout too.
    wt_ref = repo / ".worktrees" / "dispatch" / "codex" / "full-ref"
    dispatch_git.create_worktree(repo, wt_ref, "codex/full-ref", "main", full_checkout=True)
    assert _snapshot_tree(wt_ref) == _snapshot_tree(wt_plain)
    assert _run_git(wt_ref, "rev-parse", "HEAD").stdout.strip() == c2


def test_sparse_checkout_matches_plain_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-01: sparse checkouts (default excludes) match plain Git byte-for-byte."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _disable_reflink(monkeypatch)
    wt_plain = repo / ".worktrees" / "dispatch" / "codex" / "sp-plain"
    dispatch_git.create_worktree(repo, wt_plain, "codex/sp-plain", c2, full_checkout=False)

    _enable_simulated_reflink(monkeypatch)
    inodes_after_clone: dict[str, tuple[int, int]] = {}
    real_clone = sc.clone_tree

    def record_clone(seed_tree: Path, target: Path, *, timeout: float) -> None:
        real_clone(seed_tree, target, timeout=timeout)
        os.utime(target / "keep.txt", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        st = (target / "keep.txt").lstat()
        inodes_after_clone["keep.txt"] = (st.st_ino, st.st_mtime_ns)

    monkeypatch.setattr(sc, "clone_tree", record_clone)
    # Seed at c1, then sparse checkout at c2.
    wt_s1 = repo / ".worktrees" / "dispatch" / "codex" / "sp-seed"
    dispatch_git.create_worktree(repo, wt_s1, "codex/sp-seed", c1, full_checkout=False)
    inodes_after_clone.clear()
    wt_shared = repo / ".worktrees" / "dispatch" / "codex" / "sp-shared"
    dispatch_git.create_worktree(repo, wt_shared, "codex/sp-shared", c2, full_checkout=False)

    assert _snapshot_tree(wt_shared) == _snapshot_tree(wt_plain)
    assert not (wt_shared / "curriculum").exists()
    assert _run_git(wt_shared, "status", "--porcelain", "--ignored").stdout == ""
    assert _run_git(wt_shared, "config", "--worktree", "--list").stdout == _run_git(
        wt_plain, "config", "--worktree", "--list"
    ).stdout
    assert ((wt_shared / "keep.txt").lstat().st_ino, (wt_shared / "keep.txt").lstat().st_mtime_ns) == inodes_after_clone["keep.txt"]


# --------------------------------------------------------------------------------------------- AC-02


def test_no_reflink_support_falls_back_once_with_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """AC-02: if the reflink cp fails, remove attempt, log once, and succeed via plain Git."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    # The probe says yes, and the real `cp` then refuses its option on every file system.
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: True)
    monkeypatch.setattr(sc, "_CP_REFLINK", "--reflink=refused-by-test")
    host = _make_host(tmp_path, repo)
    nonce = "4" * 32
    h = pl.run_hash("t-noreflink", nonce)
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        reply = host.prepare(h, "t-noreflink", nonce, {"branch": "placed/fb", "origin_url": ORIGIN, "head": c2, "base": c1})
    assert reply["report"]["head"] == c2
    assert not (host.run_dir(h) / "checkout.partial").exists()
    assert _run_git(host.run_dir(h) / "checkout", "status", "--porcelain").stdout == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)

    caplog.clear()
    wt = repo / ".worktrees" / "dispatch" / "codex" / "noreflink-wt"
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        dispatch_git.create_worktree(repo, wt, "codex/noreflink-wt", c2, full_checkout=True)
    assert _run_git(wt, "rev-parse", "HEAD").stdout.strip() == c2
    assert _run_git(wt, "status", "--porcelain").stdout == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)


@pytest.mark.parametrize("tamper", ["edit", "delete", "chmod", "untracked", "ignored", "stray_git", "missing_dir", "corrupt_meta"])
def test_dirty_or_missing_seed_is_rebuilt_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str,
) -> None:
    """AC-02: dirty, ignored-polluted, or missing seeds are rejected, rebuilt, and never leak into checkouts."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo)
    n1, n2 = "5" * 32, "6" * 32
    h1, h2 = pl.run_hash("t-seed-init", n1), pl.run_hash("t-seed-after", n2)
    host.prepare(h1, "t-seed-init", n1, {"branch": "placed/init", "origin_url": ORIGIN, "head": c1, "base": c1})

    repo_dir = _seed_repo_dir(host.root / "seeds", repo)
    meta_path = repo_dir / "current.json"
    old_gen = json.loads(meta_path.read_text(encoding="utf-8"))["generation"]
    tree = repo_dir / "generations" / old_gen / "tree"

    if tamper == "edit":
        (tree / "keep.txt").write_text("tampered-bytes\n", encoding="utf-8")
    elif tamper == "delete":
        (tree / "keep.txt").unlink()
    elif tamper == "chmod":
        os.chmod(tree / "keep.txt", 0o700)
    elif tamper == "untracked":
        (tree / "leak.txt").write_text("other-job-work\n", encoding="utf-8")
    elif tamper == "ignored":
        (tree / "leaked.ignored").write_text("secret-login\n", encoding="utf-8")
    elif tamper == "stray_git":
        (tree / ".git").write_text("gitdir: /invalid\n", encoding="utf-8")
    elif tamper == "missing_dir":
        shutil.rmtree(repo_dir / "generations" / old_gen)
    elif tamper == "corrupt_meta":
        meta_path.write_text("{not-json", encoding="utf-8")

    host.prepare(h2, "t-seed-after", n2, {"branch": "placed/after", "origin_url": ORIGIN, "head": c2, "base": c1})
    new_gen = json.loads(meta_path.read_text(encoding="utf-8"))["generation"]
    assert new_gen != old_gen
    checkout = host.run_dir(h2) / "checkout"
    assert (checkout / "keep.txt").read_text(encoding="utf-8") == "unchanged-content\n"
    assert not ((checkout / "keep.txt").lstat().st_mode & 0o111)
    assert stat.S_IMODE((checkout / "keep.txt").lstat().st_mode) == stat.S_IMODE((repo / "keep.txt").lstat().st_mode)
    assert not (checkout / "leak.txt").exists()
    assert not (checkout / "leaked.ignored").exists()
    assert _run_git(checkout, "status", "--porcelain", "--ignored").stdout == ""


def test_stop_after_copy_cleans_up_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """AC-02: a failure or hard stop right after cp leaves no half-checkout and recovers cleanly."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)

    # 1) hands_serve: in-process failure right after copy -> cleans up partial, logs, falls back once.
    host = _make_host(tmp_path, repo, "state-stop")
    real_git = hs._git
    failed_once = False

    def fail_reset(where: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal failed_once
        if not failed_once and args[:2] == ("reset", "--mixed"):
            failed_once = True
            return subprocess.CompletedProcess(["git"], 1, b"", b"simulated crash after copy")
        return real_git(where, *args, **kwargs)

    monkeypatch.setattr(hs, "_git", fail_reset)
    n1 = "7" * 32
    h1 = pl.run_hash("t-stop-1", n1)
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        reply = host.prepare(h1, "t-stop-1", n1, {"branch": "placed/stop1", "origin_url": ORIGIN, "head": c2, "base": c1})
    assert failed_once
    assert reply["report"]["head"] == c2
    assert not (host.run_dir(h1) / "checkout.partial").exists()
    assert _run_git(host.run_dir(h1) / "checkout", "status", "--porcelain").stdout == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)

    # 2) hands_serve: simulated SIGKILL leaving checkout.partial behind before retry.
    monkeypatch.setattr(hs, "_git", real_git)
    n2 = "8" * 32
    h2 = pl.run_hash("t-stop-2", n2)
    run2 = host.run_dir(h2)
    pl._write_json(run2 / "run.json", {"task_id": "t-stop-2", "nonce": n2, "origin_url": ORIGIN}, root=host.root)
    stale_partial = run2 / "checkout.partial"
    _run_git(repo, "worktree", "add", "--no-checkout", "--detach", str(stale_partial), c1)
    (stale_partial / "leftover.txt").write_text("from-killed-copy\n", encoding="utf-8")

    reply2 = host.prepare(h2, "t-stop-2", n2, {"branch": "placed/stop2", "origin_url": ORIGIN, "head": c2, "base": c1})
    assert reply2["report"]["head"] == c2
    assert not stale_partial.exists()
    assert not (run2 / "checkout" / "leftover.txt").exists()
    assert _run_git(run2 / "checkout", "status", "--porcelain").stdout == ""

    # 3) git.create_worktree: failure right after copy cleans up partial + branch, calls on_reserved once, falls back.
    real_dg_git = dispatch_git._git
    wt_failed_once = False

    def fail_wt_reset(where: Path, *args: str, **kwargs: Any) -> str:
        nonlocal wt_failed_once
        if not wt_failed_once and "reset" in args and "--mixed" in args:
            wt_failed_once = True
            raise subprocess.CalledProcessError(1, ["git", "reset"])
        return real_dg_git(where, *args, **kwargs)

    monkeypatch.setattr(dispatch_git, "_git", fail_wt_reset)
    reserved_calls = 0

    def on_reserved() -> None:
        nonlocal reserved_calls
        reserved_calls += 1

    wt = repo / ".worktrees" / "dispatch" / "codex" / "stop-wt"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        dispatch_git.create_worktree(repo, wt, "codex/stop-wt", c2, full_checkout=True, on_reserved=on_reserved)
    assert wt_failed_once
    assert reserved_calls == 1
    assert _run_git(wt, "rev-parse", "HEAD").stdout.strip() == c2
    assert _run_git(wt, "status", "--porcelain").stdout == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)

    # 4) Pre-existing worktree path or branch must never be deleted on failure.
    monkeypatch.setattr(dispatch_git, "_git", real_dg_git)
    existing = repo / ".worktrees" / "dispatch" / "codex" / "keep-existing"
    existing.mkdir(parents=True)
    sentinel = existing / "sentinel.txt"
    sentinel.write_text("do-not-delete\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        dispatch_git.create_worktree(repo, existing, "codex/new-branch", c2, on_reserved=lambda: None)
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete\n"


def test_two_starts_at_once_and_concurrent_seed_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-02: two simultaneous starts and a start racing seed renewal both complete cleanly without harm."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)

    # 1) Two starts at the exact same time with no seed yet (Barrier-synchronized, no sleeps).
    barrier = threading.Barrier(2, timeout=15)

    def worker(idx: int, commit: str) -> None:
        barrier.wait()
        wt = repo / ".worktrees" / "dispatch" / "codex" / f"race-{idx}"
        dispatch_git.create_worktree(repo, wt, f"codex/race-{idx}", commit, full_checkout=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, 1, c1)
        f2 = pool.submit(worker, 2, c2)
        f1.result(timeout=30)
        f2.result(timeout=30)
    for idx, commit in ((1, c1), (2, c2)):
        wt = repo / ".worktrees" / "dispatch" / "codex" / f"race-{idx}"
        assert _run_git(wt, "rev-parse", "HEAD").stdout.strip() == commit
        assert _run_git(wt, "status", "--porcelain").stdout == ""

    # 2) Reader holds old generation while renewer publishes a new generation and attempts to prune old.
    seed_root = repo / ".git" / "dispatch-checkout-seed"
    repo_dir = _seed_repo_dir(seed_root, repo)
    meta_path = repo_dir / "current.json"
    doc = json.loads(meta_path.read_text(encoding="utf-8"))
    old_gen = doc["generation"]
    # Mark seed stale so the next caller renews it.
    doc["created_at"] = time.time() - sc.SEED_MAX_AGE_S - 60.0
    meta_path.write_text(json.dumps(doc), encoding="utf-8")

    reader_in_copy = threading.Event()
    allow_reader_finish = threading.Event()
    renewer_done = threading.Event()

    def reader_thread() -> None:
        with sc.acquire_seed(repo, seed_root, c1, timeout=15.0, max_age_s=sc.SEED_MAX_AGE_S * 10) as (tree, _sha):
            reader_in_copy.set()
            assert allow_reader_finish.wait(timeout=15.0)
            # Old generation tree must remain intact while reader holds its shared lock.
            assert (tree / "keep.txt").read_text(encoding="utf-8") == "unchanged-content\n"

    def renewer_thread() -> None:
        try:
            assert reader_in_copy.wait(timeout=15.0)
            with sc.acquire_seed(repo, seed_root, c2, timeout=15.0) as (tree, sha):
                assert sha == c2
                assert (tree / "added.txt").read_text(encoding="utf-8") == "added-in-c2\n"
        finally:
            renewer_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fr = pool.submit(reader_thread)
        fn = pool.submit(renewer_thread)
        assert renewer_done.wait(timeout=15.0)
        # Renewer published a new generation without deleting the old generation still in use by reader.
        new_gen = json.loads(meta_path.read_text(encoding="utf-8"))["generation"]
        assert new_gen != old_gen
        assert (repo_dir / "generations" / old_gen / "tree").is_dir()
        allow_reader_finish.set()
        fr.result(timeout=15.0)
        fn.result(timeout=15.0)

    # Once reader releases use.lock, the next renewal prunes the old generation.
    doc2 = json.loads(meta_path.read_text(encoding="utf-8"))
    doc2["created_at"] = time.time() - sc.SEED_MAX_AGE_S - 60.0
    meta_path.write_text(json.dumps(doc2), encoding="utf-8")
    with sc.acquire_seed(repo, seed_root, c2, timeout=15.0):
        pass
    assert not (repo_dir / "generations" / old_gen).exists()

    # 3) While one renewal holds renew.lock mid-build, a concurrent checkout uses the existing clean seed immediately.
    doc3 = json.loads(meta_path.read_text(encoding="utf-8"))
    doc3["created_at"] = time.time() - sc.SEED_MAX_AGE_S - 60.0
    meta_path.write_text(json.dumps(doc3), encoding="utf-8")
    build_entered = threading.Event()
    allow_build_finish = threading.Event()
    real_build = sc._build_and_publish

    def slow_build(*args: Any, **kwargs: Any) -> None:
        build_entered.set()
        assert allow_build_finish.wait(timeout=15.0)
        real_build(*args, **kwargs)

    monkeypatch.setattr(sc, "_build_and_publish", slow_build)

    def renewing_worker() -> None:
        with sc.acquire_seed(repo, seed_root, c2, timeout=15.0):
            pass

    with ThreadPoolExecutor(max_workers=1) as pool:
        fb = pool.submit(renewing_worker)
        assert build_entered.wait(timeout=15.0)
        # Concurrent checkout must succeed immediately using the clean existing seed without waiting on renew.lock.
        wt_during = repo / ".worktrees" / "dispatch" / "codex" / "during-renew"
        dispatch_git.create_worktree(repo, wt_during, "codex/during-renew", c1, full_checkout=True)
        assert _run_git(wt_during, "rev-parse", "HEAD").stdout.strip() == c1
        allow_build_finish.set()
        fb.result(timeout=15.0)


def _checkout_both_ways(tmp_path: Path, repo: Path, commit: str, name: str) -> tuple[Path, Path]:
    """One checkout of ``commit`` by each caller: ``Host.prepare`` and ``create_worktree``."""
    host = _make_host(tmp_path, repo, f"state-{name}")
    nonce = hashlib.sha256(name.encode()).hexdigest()[:32]
    h = pl.run_hash(f"t-{name}", nonce)
    host.prepare(h, f"t-{name}", nonce, {"branch": f"placed/{name}", "origin_url": ORIGIN, "head": commit, "base": commit})
    worktree = repo / ".worktrees" / "dispatch" / "codex" / name
    dispatch_git.create_worktree(repo, worktree, f"codex/{name}", commit, full_checkout=True)
    return host.run_dir(h) / "checkout", worktree


def _seed_both_callers(tmp_path: Path, repo: Path, commit: str, name: str) -> None:
    """Build at ``commit`` the seeds that ``_checkout_both_ways(..., name)`` will use."""
    (tmp_path / f"state-{name}").mkdir(mode=0o700)
    for seed_root in (tmp_path / f"state-{name}" / "seeds", repo / ".git" / "dispatch-checkout-seed"):
        with sc.acquire_seed(repo, seed_root, commit, timeout=15.0) as (_tree, sha):
            assert sha == commit


_STOPPED_RENEWAL = """
import os, sys
from pathlib import Path
from lu_machinery.dispatcher import shared_checkout as sc

repo, seed_root, commit, stop = sys.argv[1:]

def cut_off_removal(path, *args, **kwargs):
    os.unlink(Path(path) / "use.lock")
    os._exit(9)

if stop == "removal":
    sc.shutil.rmtree = cut_off_removal
else:
    sc.os.replace = lambda *args, **kwargs: os._exit(9)
with sc.acquire_seed(Path(repo), Path(seed_root), commit, timeout=15.0, max_age_s=-1.0):
    pass
"""


@pytest.mark.parametrize("stop", ["removal", "publish"])
def test_renewal_after_a_killed_renewal_leaves_only_the_current_seed(tmp_path: Path, stop: str) -> None:
    """AC-02: what a renewal killed while it removes the old seed, or before it publishes, left behind stays for ever."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    seed_root = tmp_path / "seeds"
    with sc.acquire_seed(repo, seed_root, c1, timeout=15.0):
        pass
    killed = subprocess.run(
        [sys.executable, "-c", _STOPPED_RENEWAL, str(repo), str(seed_root), c2, stop],
        cwd=Path(sc.__file__).parents[2], capture_output=True, text=True, timeout=60, check=False,
    )
    assert killed.returncode == 9, killed.stderr
    repo_dir = _seed_repo_dir(seed_root, repo)
    assert len(os.listdir(repo_dir / "generations")) == 2, "the stop must leave something to clean"

    with sc.acquire_seed(repo, seed_root, c2, timeout=15.0, max_age_s=-1.0) as (tree, sha):
        assert sha == c2
        assert os.listdir(repo_dir / "generations") == [tree.parent.name]
    assert sorted(os.listdir(repo_dir)) == ["current.json", "generations", "renew.lock"]


@pytest.mark.parametrize("where", [".gitattributes", "sub/.gitattributes"])
def test_changed_gitattributes_give_the_bytes_of_plain_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    """AC-01: a file with the same blob keeps the seed's line endings when only its ``eol`` attribute changed."""
    repo, _, _, _ = _make_fixture_repo(tmp_path)
    (repo / "sub" / "same.txt").write_text("one\ntwo\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "before")
    before = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / where).write_text("*.txt text eol=crlf\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "after")
    after = _run_git(repo, "rev-parse", "HEAD").stdout.strip()

    _disable_reflink(monkeypatch)
    plain = _checkout_both_ways(tmp_path, repo, after, "plain")
    assert (plain[0] / "sub" / "same.txt").read_bytes() == b"one\r\ntwo\r\n"
    _enable_simulated_reflink(monkeypatch)
    _seed_both_callers(tmp_path, repo, before, "shared")
    shared = _checkout_both_ways(tmp_path, repo, after, "shared")
    assert [_snapshot_tree(tree) for tree in shared] == [_snapshot_tree(tree) for tree in plain]


@pytest.mark.parametrize("change", ["edit", "untracked", "ignored"])
def test_seed_changed_during_the_copy_never_reaches_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """AC-02: bytes that enter after the seed was found clean are handed to the job as its checkout."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _run_git(repo, "config", "status.showUntrackedFiles", "no")  # must not hide the added file
    _disable_reflink(monkeypatch)
    plain = _checkout_both_ways(tmp_path, repo, c2, "plain")

    _enable_simulated_reflink(monkeypatch)
    _seed_both_callers(tmp_path, repo, c1, "shared")
    real_clone = sc.clone_tree
    copied: list[Path] = []

    def changed_clone(seed_tree: Path, target: Path, *, timeout: float) -> None:
        real_clone(seed_tree, target, timeout=timeout)
        name = {"edit": "keep.txt", "untracked": "leak.txt", "ignored": "leak.ignored"}[change]
        (target / name).write_text("other-job-work\n", encoding="utf-8")
        copied.append(target)

    monkeypatch.setattr(sc, "clone_tree", changed_clone)
    shared = _checkout_both_ways(tmp_path, repo, c2, "shared")
    assert len(copied) == 2, "both callers must have copied the changed seed"
    assert [_snapshot_tree(tree) for tree in shared] == [_snapshot_tree(tree) for tree in plain]
    assert not any(target.name.endswith(".partial") and target.exists() for target in copied)


def test_shared_checkout_runs_no_post_checkout_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-02: the step that moves the copied seed to the wanted commit runs the repository's post-checkout hook."""
    repo, c1, c2, hook_log = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    _seed_both_callers(tmp_path, repo, c1, "shared")
    for tree in _checkout_both_ways(tmp_path, repo, c2, "shared"):
        assert _run_git(tree, "rev-parse", "HEAD").stdout.strip() == c2
    assert not hook_log.exists()


@pytest.mark.parametrize("full", [True, False])
def test_withheld_files_never_lie_in_the_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: bool) -> None:
    """AC-02: the copy of the whole seed puts withheld files into the job's folder before the sparse rules remove them."""
    repo, _, c2, _ = _make_fixture_repo(tmp_path)
    trees = repo / ".worktrees" / "dispatch" / "codex"
    _disable_reflink(monkeypatch)
    dispatch_git.create_worktree(repo, trees / "plain", "codex/plain", c2, full_checkout=full, withheld_paths=("withheld.txt",))

    _enable_simulated_reflink(monkeypatch)
    real_clone = sc.clone_tree
    seen: list[str] = []

    def watching_clone(seed_tree: Path, target: Path, *, timeout: float) -> None:
        real_clone(seed_tree, target, timeout=timeout)
        seen.extend(str(path) for path in target.rglob("withheld.txt"))

    monkeypatch.setattr(sc, "clone_tree", watching_clone)
    dispatch_git.create_worktree(repo, trees / "shared", "codex/shared", c2, full_checkout=full, withheld_paths=("withheld.txt",))
    assert seen == []
    assert not (trees / "shared" / "withheld.txt").exists()
    assert _snapshot_tree(trees / "shared") == _snapshot_tree(trees / "plain")


# --------------------------------------------------------------------------------------------- AC-03


def test_ext4_git_calls_unchanged_for_hands_serve_and_create_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-03: without reflink support (ext4), both callers invoke the exact same Git commands as before."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _disable_reflink(monkeypatch)

    # 1) hands_serve.Host.prepare
    host = _make_host(tmp_path, repo)
    hs_calls: list[tuple[str, ...]] = []
    real_hs_git = hs._git

    def record_hs_git(where: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        hs_calls.append(args)
        return real_hs_git(where, *args, **kwargs)

    monkeypatch.setattr(hs, "_git", record_hs_git)
    nonce = "9" * 32
    h = pl.run_hash("t-ext4", nonce)
    host.prepare(h, "t-ext4", nonce, {"branch": "placed/ext4", "origin_url": ORIGIN, "head": c2, "base": c1})
    checkout = host.run_dir(h) / "checkout"
    worktree_calls = [args for args in hs_calls if args and args[0] == "worktree"]
    assert worktree_calls == [
        ("worktree", "prune"),
        ("worktree", "add", "-B", "placed/ext4", str(checkout), c2),
    ]
    assert not any(args and args[0] in ("reset", "checkout", "read-tree", "checkout-index") for args in hs_calls)
    assert not (host.root / "seeds").exists()

    # 2) git.create_worktree (full and sparse)
    dg_calls: list[tuple[str, ...]] = []
    real_dg_git = dispatch_git._git

    def record_dg_git(where: Path, *args: str, **kwargs: Any) -> str:
        dg_calls.append(args)
        return real_dg_git(where, *args, **kwargs)

    monkeypatch.setattr(dispatch_git, "_git", record_dg_git)
    wt_full = repo / ".worktrees" / "dispatch" / "codex" / "ext4-full"
    dispatch_git.create_worktree(repo, wt_full, "codex/ext4-full", c2, full_checkout=True)
    assert dg_calls == [
        ("config", "--local", "extensions.worktreeConfig", "true"),
        ("worktree", "add", "--no-checkout", "--no-track", "-b", "codex/ext4-full", str(wt_full), c2),
        ("sparse-checkout", "disable"),
        ("reset", "--hard", c2),
    ]

    dg_calls.clear()
    wt_sparse = repo / ".worktrees" / "dispatch" / "codex" / "ext4-sparse"
    dispatch_git.create_worktree(repo, wt_sparse, "codex/ext4-sparse", c2, full_checkout=False)
    assert dg_calls[0] == ("worktree", "add", "--no-checkout", "--no-track", "-b", "codex/ext4-sparse", str(wt_sparse), c2)
    assert dg_calls[1][:3] == ("sparse-checkout", "set", "--no-cone")
    assert dg_calls[2] == ("reset", "--hard", c2)
    assert len(dg_calls) == 3
    assert not (repo / ".git" / "dispatch-checkout-seed").exists()


# --------------------------------------------------------------------------------------------- AC-04


def test_edit_in_checkout_changes_neither_seed_nor_sibling_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-04: editing, chmodding, deleting, or adding files in one checkout never alters the seed or siblings."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo)

    n1, n2 = "a" * 32, "b" * 32
    h1, h2 = pl.run_hash("t-iso-1", n1), pl.run_hash("t-iso-2", n2)
    host.prepare(h1, "t-iso-1", n1, {"branch": "placed/iso1", "origin_url": ORIGIN, "head": c1, "base": c1})
    host.prepare(h2, "t-iso-2", n2, {"branch": "placed/iso2", "origin_url": ORIGIN, "head": c2, "base": c1})

    c_one = host.run_dir(h1) / "checkout"
    c_two = host.run_dir(h2) / "checkout"
    repo_dir = _seed_repo_dir(host.root / "seeds", repo)
    gen_id = json.loads((repo_dir / "current.json").read_text(encoding="utf-8"))["generation"]
    seed_tree = repo_dir / "generations" / gen_id / "tree"
    seed_before = _snapshot_tree(seed_tree)
    sibling_before = _snapshot_tree(c_two)

    # Mutate checkout 1 aggressively.
    (c_one / "keep.txt").write_text("mutated-in-checkout-1\n", encoding="utf-8")
    os.chmod(c_one / "keep.txt", 0o700)
    (c_one / "change.txt").unlink()
    (c_one / "brand-new.txt").write_text("only-in-checkout-1\n", encoding="utf-8")

    assert _snapshot_tree(seed_tree) == seed_before
    assert _snapshot_tree(c_two) == sibling_before
    assert _run_git(c_two, "status", "--porcelain", "--ignored").stdout == ""
    assert sc._seed_clean(repo / ".git", repo_dir / "generations" / gen_id, c1, 30.0)
