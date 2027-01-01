"""Reflink shared worktree checkouts: parity, fault handling, concurrency, ext4 invariance, isolation (#2742).

Defect classes covered:
- AC-01/F1-F7: interrupted seed removal/publish leaks generations (F1); .gitattributes change leaves wrong bytes (F2);
  seed index tampering or dirty/untracked/ignored status slips into checkout (F3); post-checkout hook runs during shared
  checkout (F4); withheld paths are written to disk before sparse filtering (F5); seed build blocks the peer host lock
  (F6); non-reflink tests fail when host test scratch is on XFS with reflink (F7).
- AC-02: ext4 hosts run extra Git commands or create seed directories when reflink is unsupported.
- AC-03: missing reflink support, dirty/missing seed, mid-checkout stop after copy, or concurrent starts/renewals
  corrupt a checkout, leak ignored/dirty files, hang, or fail instead of falling back cleanly.
- AC-04: editing a shared checkout mutates the seed or another checkout created from the same seed.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
            st = (Path(dirpath) / name).lstat()
            out[(rel_dir / name).as_posix()] = ("dir", stat.S_IMODE(st.st_mode), None)
        for name in sorted(filenames):
            if rel_dir == Path(".") and name == ".git":
                continue
            p = Path(dirpath) / name
            st = p.lstat()
            out[(rel_dir / name).as_posix()] = (
                ("link", None, os.readlink(p)) if stat.S_ISLNK(st.st_mode) else ("file", stat.S_IMODE(st.st_mode), p.read_bytes())
            )
    return out


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    _run_git(repo, "init", "-q", "-b", "main")
    _run_git(repo, "config", "user.name", "Fixture")
    _run_git(repo, "config", "user.email", "fixture@example.invalid")
    _run_git(repo, "remote", "add", "origin", ORIGIN)


def _write_files(root: Path, files: dict[str, str | bytes]) -> None:
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body) if isinstance(body, bytes) else p.write_text(body, encoding="utf-8")


def _commit(repo: Path, msg: str) -> str:
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", msg)
    return _run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str, str, Path]:
    """Build a two-commit repo covering modes, symlinks, dotfiles, D/F swaps, sparse dirs, and ignored files."""
    repo = tmp_path / "primary"
    _init_repo(repo)
    hook_log = tmp_path / "post-checkout.log"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho \"$1 $2 $3\" >> '{hook_log}'\n", encoding="utf-8")
    os.chmod(hook, 0o700)
    _write_files(repo, {
        ".gitignore": "*.ignored\ndata/\n.worktrees/\n", ".hidden": "dot-v1\n", "keep.txt": "unchanged-content\n",
        "change.txt": "version-1\n", "remove.txt": "removed-in-c2\n", "df_swap": "was-a-file\n",
        "mode_flip.sh": "#!/bin/sh\necho flip\n", "sym_flip": "was-regular\n", "withheld.txt": "withheld-secret\n",
        "sub/exec.sh": "#!/bin/sh\necho ok\n", "curriculum/a.md": "curr-a-v1\n", "curriculum/drop.md": "curr-drop\n",
    })
    os.chmod(repo / "sub" / "exec.sh", 0o700)
    (repo / "sub" / "rel_link").symlink_to("../keep.txt")
    c1 = _commit(repo, "c1")
    for rel in ("remove.txt", "df_swap", "sym_flip", "curriculum/drop.md"):
        (repo / rel).unlink()
    _write_files(repo, {
        "change.txt": "version-2\n", "added.txt": "added-in-c2\n", "df_swap/nested.txt": "now-a-dir\n",
        "curriculum/a.md": "curr-a-v2\n", "curriculum/new.md": "curr-new\n",
    })
    os.chmod(repo / "mode_flip.sh", 0o700)
    (repo / "sym_flip").symlink_to("keep.txt")
    c2 = _commit(repo, "c2")
    _write_files(repo, {"private.ignored": "login-token\n", "data/sources.db": "sqlite-bytes\n"})
    return repo, c1, c2, hook_log


def _enable_simulated_reflink(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the full shared-checkout path on ext4 CI runners using ``cp -a --reflink=auto``."""
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: True)
    monkeypatch.setattr(sc, "_CP_REFLINK", "--reflink=auto")


def _make_host(tmp_path: Path, primary: Path, name: str = "state", *, lock_timeout_s: float = 30.0) -> hs.Host:
    state = tmp_path / name
    state.mkdir(mode=0o700)
    settings = hs.ServeSettings(
        server="peer-a", state_root=state, wheel_sha256=WHEEL, repositories={ORIGIN: primary}, lock_timeout_s=lock_timeout_s,
    )
    return hs.Host(settings, tmp_path / f"{name}.json")


def _prepare(host: hs.Host, task_id: str, nonce: str, branch: str, head: str, base: str) -> tuple[Path, dict[str, Any]]:
    h = pl.run_hash(task_id, nonce)
    reply = host.prepare(h, task_id, nonce, {"branch": branch, "origin_url": ORIGIN, "head": head, "base": base})
    return host.run_dir(h) / "checkout", reply


def _wt(repo: Path, name: str) -> Path:
    return repo / ".worktrees" / "dispatch" / "codex" / name


def _seed_repo_dir(seed_root: Path, repo: Path) -> Path:
    git_dir = Path(_run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
    return seed_root / hashlib.sha256(str(git_dir.resolve()).encode("utf-8")).hexdigest()[:16]


def _expire_seed(meta_path: Path) -> str:
    doc = json.loads(meta_path.read_text(encoding="utf-8"))
    doc["created_at"] = time.time() - sc.SEED_MAX_AGE_S - 60.0
    meta_path.write_text(json.dumps(doc), encoding="utf-8")
    return str(doc["generation"])


def _inode_sig(path: Path) -> tuple[int, int]:
    st = path.lstat()
    return st.st_ino, st.st_mtime_ns


def _clean_status(path: Path) -> str:
    return _run_git(path, "status", "--porcelain", "--ignored").stdout


def _track_inodes(monkeypatch: pytest.MonkeyPatch, rels: tuple[str, ...]) -> dict[str, tuple[int, int]]:
    recorded: dict[str, tuple[int, int]] = {}
    real_clone = sc.clone_tree

    def record_clone(seed_tree: Path, target: Path, *, timeout: float) -> None:
        real_clone(seed_tree, target, timeout=timeout)
        # Sentinel mtime: unchanged files keep inode+mtime across reset --mixed + checkout (reset --hard replaces it).
        for rel in rels:
            os.utime(target / rel, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            recorded[rel] = _inode_sig(target / rel)

    monkeypatch.setattr(sc, "clone_tree", record_clone)
    return recorded


def test_full_checkout_matches_plain_git_for_hands_serve_and_create_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-01: full checkouts made via shared seed match plain Git byte-for-byte and keep unchanged inodes."""
    repo, c1, c2, hook_log = _make_fixture_repo(tmp_path)
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: False)
    placed_plain, _ = _prepare(_make_host(tmp_path, repo, "state-plain"), "t-plain", "1" * 32, "placed/plain", c2, c1)
    wt_plain = _wt(repo, "full-plain")
    dispatch_git.create_worktree(repo, wt_plain, "codex/full-plain", c2, full_checkout=True)

    _enable_simulated_reflink(monkeypatch)
    inodes = _track_inodes(monkeypatch, ("keep.txt", "sub/exec.sh"))
    host_shared = _make_host(tmp_path, repo, "state-shared")
    _prepare(host_shared, "t-s1", "2" * 32, "placed/s1", c1, c1)
    hook_lines_before = len(hook_log.read_text(encoding="utf-8").splitlines()) if hook_log.exists() else 0
    inodes.clear()
    placed_shared, _ = _prepare(host_shared, "t-s2", "3" * 32, "placed/s2", c2, c1)
    assert _snapshot_tree(placed_shared) == _snapshot_tree(placed_plain) and _clean_status(placed_shared) == ""
    assert _run_git(placed_shared, "rev-parse", "HEAD").stdout.strip() == c2
    assert _run_git(placed_shared, "symbolic-ref", "--short", "HEAD").stdout.strip() == "placed/s2"
    assert not (placed_shared / "private.ignored").exists() and not (placed_shared / "data").exists()
    assert all(_inode_sig(placed_shared / rel) == inodes[rel] for rel in ("keep.txt", "sub/exec.sh"))
    assert (len(hook_log.read_text(encoding="utf-8").splitlines()) if hook_log.exists() else 0) == hook_lines_before

    dispatch_git.create_worktree(repo, _wt(repo, "full-seed"), "codex/full-seed", c1, full_checkout=True)
    inodes.clear()
    wt_shared = _wt(repo, "full-shared")
    dispatch_git.create_worktree(repo, wt_shared, "codex/full-shared", c2, full_checkout=True)
    assert _snapshot_tree(wt_shared) == _snapshot_tree(wt_plain) and _clean_status(wt_shared) == ""
    assert _run_git(wt_shared, "rev-parse", "HEAD").stdout.strip() == c2
    assert _run_git(wt_shared, "symbolic-ref", "--short", "HEAD").stdout.strip() == "codex/full-shared"
    assert _run_git(wt_shared, "config", "--worktree", "--list", check=False).stdout == _run_git(
        wt_plain, "config", "--worktree", "--list", check=False
    ).stdout
    assert all(_inode_sig(wt_shared / rel) == inodes[rel] for rel in ("keep.txt", "sub/exec.sh"))

    wt_ref = _wt(repo, "full-ref")
    dispatch_git.create_worktree(repo, wt_ref, "codex/full-ref", "main", full_checkout=True)
    assert _snapshot_tree(wt_ref) == _snapshot_tree(wt_plain) and _run_git(wt_ref, "rev-parse", "HEAD").stdout.strip() == c2


def test_sparse_checkout_matches_plain_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-01: sparse checkouts (default excludes) match plain Git byte-for-byte and keep unchanged inodes."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: False)
    wt_plain = _wt(repo, "sp-plain")
    dispatch_git.create_worktree(repo, wt_plain, "codex/sp-plain", c2, full_checkout=False)
    _enable_simulated_reflink(monkeypatch)
    inodes = _track_inodes(monkeypatch, ("keep.txt",))
    dispatch_git.create_worktree(repo, _wt(repo, "sp-seed"), "codex/sp-seed", c1, full_checkout=False)
    inodes.clear()
    wt_shared = _wt(repo, "sp-shared")
    dispatch_git.create_worktree(repo, wt_shared, "codex/sp-shared", c2, full_checkout=False)
    assert _snapshot_tree(wt_shared) == _snapshot_tree(wt_plain) and not (wt_shared / "curriculum").exists()
    assert _clean_status(wt_shared) == "" and _inode_sig(wt_shared / "keep.txt") == inodes["keep.txt"]
    assert _run_git(wt_shared, "config", "--worktree", "--list").stdout == _run_git(wt_plain, "config", "--worktree", "--list").stdout


def test_no_reflink_support_falls_back_once_with_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """AC-03/F7: if cp --reflink=always fails (simulated independent of host FS), clean up, log once, and fall back."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: True)
    real_run = sc.subprocess.run
    monkeypatch.setattr(
        sc.subprocess, "run",
        lambda cmd, *a, **kw: (subprocess.CompletedProcess(cmd, 1, b"", b"Operation not supported")
                               if cmd and cmd[0] == "cp" else real_run(cmd, *a, **kw)),
    )
    host = _make_host(tmp_path, repo)
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        checkout, reply = _prepare(host, "t-noreflink", "4" * 32, "placed/fb", c2, c1)
    assert reply["report"]["head"] == c2 and not checkout.with_name("checkout.partial").exists()
    assert _clean_status(checkout) == "" and any("shared checkout fallback:" in r.message for r in caplog.records)

    caplog.clear()
    wt = _wt(repo, "noreflink-wt")
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        dispatch_git.create_worktree(repo, wt, "codex/noreflink-wt", c2, full_checkout=True)
    assert _run_git(wt, "rev-parse", "HEAD").stdout.strip() == c2 and _clean_status(wt) == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)


@pytest.mark.parametrize("tamper", ["edit", "delete", "chmod", "untracked", "ignored", "stray_git", "missing_dir", "corrupt_meta"])
def test_dirty_or_missing_seed_is_rebuilt_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str) -> None:
    """AC-03/AC-04: dirty, ignored-polluted, or missing seeds are rejected, rebuilt, and never leak into checkouts."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo)
    _prepare(host, "t-seed-init", "5" * 32, "placed/init", c1, c1)

    repo_dir = _seed_repo_dir(host.root / "seeds", repo)
    meta_path = repo_dir / "current.json"
    old_gen = json.loads(meta_path.read_text(encoding="utf-8"))["generation"]
    tree = repo_dir / "generations" / old_gen / "tree"
    actions = {
        "edit": lambda: (tree / "keep.txt").write_text("tampered-bytes\n", encoding="utf-8"),
        "delete": (tree / "keep.txt").unlink,
        "chmod": lambda: os.chmod(tree / "keep.txt", 0o700),
        "untracked": lambda: (tree / "leak.txt").write_text("other-job-work\n", encoding="utf-8"),
        "ignored": lambda: (tree / "leaked.ignored").write_text("secret-login\n", encoding="utf-8"),
        "stray_git": lambda: (tree / ".git").write_text("gitdir: /invalid\n", encoding="utf-8"),
        "missing_dir": lambda: shutil.rmtree(repo_dir / "generations" / old_gen),
        "corrupt_meta": lambda: meta_path.write_text("{not-json", encoding="utf-8"),
    }
    actions[tamper]()

    checkout, _ = _prepare(host, "t-seed-after", "6" * 32, "placed/after", c2, c1)
    assert json.loads(meta_path.read_text(encoding="utf-8"))["generation"] != old_gen
    assert (checkout / "keep.txt").read_text(encoding="utf-8") == "unchanged-content\n"
    assert stat.S_IMODE((checkout / "keep.txt").lstat().st_mode) == stat.S_IMODE((repo / "keep.txt").lstat().st_mode)
    assert not (checkout / "leak.txt").exists() and not (checkout / "leaked.ignored").exists()
    assert _run_git(checkout, "status", "--porcelain", "--ignored").stdout == ""


def test_stop_after_copy_cleans_up_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """AC-03: a failure or hard stop right after cp leaves no half-checkout and recovers cleanly."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)

    # 1) hands_serve: in-process failure right after copy -> cleans up partial, logs, falls back once.
    host = _make_host(tmp_path, repo, "state-stop")
    real_git, failed_once = hs._git, False

    def fail_reset(where: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal failed_once
        if not failed_once and args[:2] == ("reset", "--mixed"):
            failed_once = True
            return subprocess.CompletedProcess(["git"], 1, b"", b"simulated crash after copy")
        return real_git(where, *args, **kwargs)

    monkeypatch.setattr(hs, "_git", fail_reset)
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        checkout, reply = _prepare(host, "t-stop-1", "7" * 32, "placed/stop1", c2, c1)
    assert failed_once and reply["report"]["head"] == c2
    assert not checkout.with_name("checkout.partial").exists()
    assert _run_git(checkout, "status", "--porcelain").stdout == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)

    # 2) hands_serve: simulated SIGKILL leaving checkout.partial behind before retry.
    monkeypatch.setattr(hs, "_git", real_git)
    n2 = "8" * 32
    run2 = host.run_dir(pl.run_hash("t-stop-2", n2))
    pl._write_json(run2 / "run.json", {"task_id": "t-stop-2", "nonce": n2, "origin_url": ORIGIN}, root=host.root)
    stale_partial = run2 / "checkout.partial"
    _run_git(repo, "worktree", "add", "--no-checkout", "--detach", str(stale_partial), c1)
    (stale_partial / "leftover.txt").write_text("from-killed-copy\n", encoding="utf-8")
    checkout2, reply2 = _prepare(host, "t-stop-2", n2, "placed/stop2", c2, c1)
    assert reply2["report"]["head"] == c2 and not stale_partial.exists()
    assert not (checkout2 / "leftover.txt").exists() and _run_git(checkout2, "status", "--porcelain").stdout == ""

    # 3) git.create_worktree: failure right after copy cleans up partial + branch, calls on_reserved once, falls back.
    real_dg_git, wt_failed_once, reserved_calls = dispatch_git._git, False, 0

    def fail_wt_reset(where: Path, *args: str, **kwargs: Any) -> str:
        nonlocal wt_failed_once
        if not wt_failed_once and "reset" in args and "--mixed" in args:
            wt_failed_once = True
            raise subprocess.CalledProcessError(1, ["git", "reset"])
        return real_dg_git(where, *args, **kwargs)

    monkeypatch.setattr(dispatch_git, "_git", fail_wt_reset)

    def on_reserved() -> None:
        nonlocal reserved_calls
        reserved_calls += 1

    wt = _wt(repo, "stop-wt")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        dispatch_git.create_worktree(repo, wt, "codex/stop-wt", c2, full_checkout=True, on_reserved=on_reserved)
    assert wt_failed_once and reserved_calls == 1
    assert _run_git(wt, "rev-parse", "HEAD").stdout.strip() == c2 and _run_git(wt, "status", "--porcelain").stdout == ""
    assert any("shared checkout fallback:" in r.message for r in caplog.records)

    # 4) Pre-existing worktree path must never be deleted on failure.
    monkeypatch.setattr(dispatch_git, "_git", real_dg_git)
    existing = _wt(repo, "keep-existing")
    existing.mkdir(parents=True)
    (existing / "sentinel.txt").write_text("do-not-delete\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        dispatch_git.create_worktree(repo, existing, "codex/new-branch", c2, on_reserved=lambda: None)
    assert (existing / "sentinel.txt").read_text(encoding="utf-8") == "do-not-delete\n"


def test_two_starts_at_once_and_concurrent_seed_renewal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-03: two simultaneous starts and a start racing seed renewal both complete cleanly without harm."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    barrier = threading.Barrier(2, timeout=15)

    def worker(idx: int, commit: str) -> None:
        barrier.wait()
        dispatch_git.create_worktree(repo, _wt(repo, f"race-{idx}"), f"codex/race-{idx}", commit, full_checkout=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1, f2 = pool.submit(worker, 1, c1), pool.submit(worker, 2, c2)
        f1.result(timeout=30)
        f2.result(timeout=30)
    for idx, commit in ((1, c1), (2, c2)):
        assert _run_git(_wt(repo, f"race-{idx}"), "rev-parse", "HEAD").stdout.strip() == commit
        assert _run_git(_wt(repo, f"race-{idx}"), "status", "--porcelain").stdout == ""

    # Reader holds old generation while renewer publishes a new generation and prunes old on the next renewal.
    seed_root = repo / ".git" / "dispatch-checkout-seed"
    repo_dir = _seed_repo_dir(seed_root, repo)
    meta_path = repo_dir / "current.json"
    old_gen = _expire_seed(meta_path)
    reader_in_copy, allow_reader, renewer_done = threading.Event(), threading.Event(), threading.Event()

    def reader_thread() -> None:
        with sc.acquire_seed(repo, seed_root, c1, timeout=15.0, max_age_s=sc.SEED_MAX_AGE_S * 10) as (tree, _sha):
            reader_in_copy.set()
            assert allow_reader.wait(timeout=15.0)
            assert (tree / "keep.txt").read_text(encoding="utf-8") == "unchanged-content\n"

    def renewer_thread() -> None:
        try:
            assert reader_in_copy.wait(timeout=15.0)
            with sc.acquire_seed(repo, seed_root, c2, timeout=15.0) as (tree, sha):
                assert sha == c2 and (tree / "added.txt").read_text(encoding="utf-8") == "added-in-c2\n"
        finally:
            renewer_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fr, fn = pool.submit(reader_thread), pool.submit(renewer_thread)
        assert renewer_done.wait(timeout=15.0)
        assert json.loads(meta_path.read_text(encoding="utf-8"))["generation"] != old_gen
        assert (repo_dir / "generations" / old_gen / "tree").is_dir()
        allow_reader.set()
        fr.result(timeout=15.0)
        fn.result(timeout=15.0)

    _expire_seed(meta_path)
    with sc.acquire_seed(repo, seed_root, c2, timeout=15.0):
        pass
    assert not (repo_dir / "generations" / old_gen).exists()

    # While one renewal holds renew.lock mid-build, a concurrent checkout uses the clean existing seed immediately.
    _expire_seed(meta_path)
    build_entered, allow_build = threading.Event(), threading.Event()
    real_build = sc._build_and_publish

    def slow_build(*args: Any, **kwargs: Any) -> None:
        build_entered.set()
        assert allow_build.wait(timeout=15.0)
        real_build(*args, **kwargs)

    def renewing_worker() -> None:
        with sc.acquire_seed(repo, seed_root, c2, timeout=15.0):
            pass

    monkeypatch.setattr(sc, "_build_and_publish", slow_build)
    with ThreadPoolExecutor(max_workers=1) as pool:
        fb = pool.submit(renewing_worker)
        assert build_entered.wait(timeout=15.0)
        wt_during = _wt(repo, "during-renew")
        dispatch_git.create_worktree(repo, wt_during, "codex/during-renew", c1, full_checkout=True)
        assert _run_git(wt_during, "rev-parse", "HEAD").stdout.strip() == c1
        allow_build.set()
        fb.result(timeout=15.0)


# --------------------------------------------------------------------------------------------- Ext4 & Isolation


def test_ext4_git_calls_unchanged_for_hands_serve_and_create_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-02/F7: when reflink is unsupported (patched independent of host FS), Git calls match plain Git exactly."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    monkeypatch.setattr(sc, "supports_reflink", lambda _d: False)

    host = _make_host(tmp_path, repo)
    hs_calls: list[tuple[str, ...]] = []
    real_hs_git = hs._git
    monkeypatch.setattr(hs, "_git", lambda w, *a, **kw: (hs_calls.append(a), real_hs_git(w, *a, **kw))[1])
    checkout, _ = _prepare(host, "t-ext4", "9" * 32, "placed/ext4", c2, c1)
    assert [a for a in hs_calls if a and a[0] == "worktree"] == [
        ("worktree", "prune"),
        ("worktree", "add", "-B", "placed/ext4", str(checkout), c2),
    ]
    assert not any(a and a[0] in ("reset", "checkout", "read-tree", "checkout-index") for a in hs_calls)
    assert not (host.root / "seeds").exists()

    dg_calls: list[tuple[str, ...]] = []
    real_dg_git = dispatch_git._git
    monkeypatch.setattr(dispatch_git, "_git", lambda w, *a, **kw: (dg_calls.append(a), real_dg_git(w, *a, **kw))[1])
    wt_full = _wt(repo, "ext4-full")
    dispatch_git.create_worktree(repo, wt_full, "codex/ext4-full", c2, full_checkout=True)
    assert dg_calls == [
        ("config", "--local", "extensions.worktreeConfig", "true"),
        ("worktree", "add", "--no-checkout", "--no-track", "-b", "codex/ext4-full", str(wt_full), c2),
        ("sparse-checkout", "disable"),
        ("reset", "--hard", c2),
    ]

    dg_calls.clear()
    wt_sparse = _wt(repo, "ext4-sparse")
    dispatch_git.create_worktree(repo, wt_sparse, "codex/ext4-sparse", c2, full_checkout=False)
    assert dg_calls[0] == ("worktree", "add", "--no-checkout", "--no-track", "-b", "codex/ext4-sparse", str(wt_sparse), c2)
    assert dg_calls[1][:3] == ("sparse-checkout", "set", "--no-cone")
    assert dg_calls[2] == ("reset", "--hard", c2) and len(dg_calls) == 3
    assert not (repo / ".git" / "dispatch-checkout-seed").exists()


def test_edit_in_checkout_changes_neither_seed_nor_sibling_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-04: editing, chmodding, deleting, or adding files in one checkout never alters the seed or siblings."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo)
    c_one, _ = _prepare(host, "t-iso-1", "a" * 32, "placed/iso1", c1, c1)
    c_two, _ = _prepare(host, "t-iso-2", "b" * 32, "placed/iso2", c2, c1)

    repo_dir = _seed_repo_dir(host.root / "seeds", repo)
    gen_id = json.loads((repo_dir / "current.json").read_text(encoding="utf-8"))["generation"]
    seed_tree = repo_dir / "generations" / gen_id / "tree"
    seed_before, sibling_before = _snapshot_tree(seed_tree), _snapshot_tree(c_two)

    (c_one / "keep.txt").write_text("mutated-in-checkout-1\n", encoding="utf-8")
    os.chmod(c_one / "keep.txt", 0o700)
    (c_one / "change.txt").unlink()
    (c_one / "brand-new.txt").write_text("only-in-checkout-1\n", encoding="utf-8")

    assert _snapshot_tree(seed_tree) == seed_before and _snapshot_tree(c_two) == sibling_before
    assert _run_git(c_two, "status", "--porcelain", "--ignored").stdout == ""
    assert sc._seed_clean(repo / ".git", repo_dir / "generations" / gen_id, c1, 30.0)


# --------------------------------------------------------------------------------------------- F1-F7


def test_f1_interrupted_seed_removal_and_publish_cleaned_on_next_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: kill after unlinking use.lock during removal or before publish leaves no permanent seed residue."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    seed_root = tmp_path / "seeds"
    with sc.acquire_seed(repo, seed_root, c1, timeout=15.0):
        pass
    repo_dir = _seed_repo_dir(seed_root, repo)
    gens_dir, meta_path = repo_dir / "generations", repo_dir / "current.json"
    gen1 = _expire_seed(meta_path)

    # Part 1: kill during removal right after use.lock is unlinked, leaving tree/ intact.
    real_rmtree, killed_once = sc.shutil.rmtree, False

    def kill_after_lock_unlink(target: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal killed_once
        p = Path(target)
        if not killed_once and p.parent == gens_dir:
            killed_once = True
            (p / "use.lock").unlink()
            raise RuntimeError("simulated kill mid-rmtree")
        real_rmtree(target, *args, **kwargs)

    monkeypatch.setattr(sc.shutil, "rmtree", kill_after_lock_unlink)
    with pytest.raises(RuntimeError, match="simulated kill"):
        with sc.acquire_seed(repo, seed_root, c2, timeout=15.0):
            pass
    assert killed_once and not (gens_dir / gen1).exists()
    monkeypatch.setattr(sc.shutil, "rmtree", real_rmtree)

    _expire_seed(meta_path)
    with sc.acquire_seed(repo, seed_root, c2, timeout=15.0):
        pass
    assert os.listdir(gens_dir) == [json.loads(meta_path.read_text(encoding="utf-8"))["generation"]]

    # Part 2: temp metadata is written inside the generation (never repo_dir) so kill before os.replace leaks nothing.
    real_replace, seen_src = sc.os.replace, []

    def kill_before_replace(src: Any, dst: Any) -> None:
        if Path(dst) == meta_path:
            seen_src.append(Path(src))
            raise RuntimeError("simulated kill before publish")
        real_replace(src, dst)

    _expire_seed(meta_path)
    monkeypatch.setattr(sc.os, "replace", kill_before_replace)
    with pytest.raises(RuntimeError, match="simulated kill before publish"):
        with sc.acquire_seed(repo, seed_root, c1, timeout=15.0):
            pass
    assert seen_src and seen_src[0].parent.parent == gens_dir and list(repo_dir.glob(".current*")) == []


def test_f2_gitattributes_change_falls_back_to_plain_git_for_both_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """F2: changed root or nested .gitattributes between seed and target falls back so file bytes match plain Git."""
    repo = tmp_path / "attr-repo"
    _init_repo(repo)
    _write_files(repo, {".gitattributes": "*.txt text eol=crlf\n", "a.txt": b"l1\nl2\n", "sub/b.dat": b"x1\nx2\n"})
    c1 = _commit(repo, "c1")
    _write_files(repo, {".gitattributes": "*.txt text eol=lf\n"})
    c2 = _commit(repo, "c2")
    _write_files(repo, {"sub/.gitattributes": "*.dat text eol=crlf\n"})
    c3 = _commit(repo, "c3")

    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo, "state-attr")
    _prepare(host, "a1", "c" * 32, "placed/a1", c1, c1)
    for tid, nonce, target, rel, expected in (
        ("a2", "d" * 32, c2, "a.txt", b"l1\nl2\n"),
        ("a3", "e" * 32, c3, "sub/b.dat", b"x1\r\nx2\r\n"),
    ):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
            placed, _ = _prepare(host, tid, nonce, f"placed/{tid}", target, c1)
        assert (placed / rel).read_bytes() == expected and _run_git(placed, "status", "--porcelain").stdout == ""
        assert any("gitattributes_changed" in r.message for r in caplog.records)

    dispatch_git.create_worktree(repo, _wt(repo, "attr-seed"), "codex/attr-seed", c1, full_checkout=True)
    wt2 = _wt(repo, "attr-c2")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        dispatch_git.create_worktree(repo, wt2, "codex/attr-c2", c2, full_checkout=True)
    assert (wt2 / "a.txt").read_bytes() == b"l1\nl2\n" and _run_git(wt2, "status", "--porcelain").stdout == ""
    assert any("gitattributes_changed" in r.message for r in caplog.records)


def test_f3_tampered_seed_index_and_dirty_status_fall_back_for_both_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """F3: assume-unchanged seed tampering, untracked files under showUntrackedFiles=no, and ignored files fall back."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)

    def tamper_seed_index(seed_root: Path) -> None:
        rdir = _seed_repo_dir(seed_root, repo)
        gdir = rdir / "generations" / json.loads((rdir / "current.json").read_text(encoding="utf-8"))["generation"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_INDEX_FILE=str(gdir / "index"), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(
            ["git", f"--git-dir={repo / '.git'}", f"--work-tree={gdir / 'tree'}", "update-index", "--assume-unchanged", "keep.txt"],
            check=True, env=env, timeout=30,
        )
        (gdir / "tree" / "keep.txt").write_text("tampered-via-index\n", encoding="utf-8")
        assert sc._seed_clean(repo / ".git", gdir, c1, 30.0)

    host = _make_host(tmp_path, repo, "state-f3")
    _prepare(host, "f3-1", "f" * 32, "placed/f3-1", c1, c1)
    tamper_seed_index(host.root / "seeds")
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        placed, _ = _prepare(host, "f3-2", "0" * 32, "placed/f3-2", c2, c1)
    assert (placed / "keep.txt").read_text(encoding="utf-8") == "unchanged-content\n"
    assert any("checkout_dirty" in r.message for r in caplog.records)

    dispatch_git.create_worktree(repo, _wt(repo, "f3-seed"), "codex/f3-seed", c1, full_checkout=True)
    tamper_seed_index(repo / ".git" / "dispatch-checkout-seed")
    wt2 = _wt(repo, "f3-wt")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        dispatch_git.create_worktree(repo, wt2, "codex/f3-wt", c2, full_checkout=True)
    assert (wt2 / "keep.txt").read_text(encoding="utf-8") == "unchanged-content\n"
    assert any("checkout_dirty" in r.message for r in caplog.records)

    # --untracked-files=normal and --ignored catch stray untracked/ignored files even when showUntrackedFiles=no.
    shutil.rmtree(repo / ".git" / "dispatch-checkout-seed")
    _run_git(repo, "config", "status.showUntrackedFiles", "no")
    real_clone = sc.clone_tree
    for name in ("stray.txt", "stray.ignored"):
        def inject_stray(seed_tree: Path, target: Path, *, timeout: float, fname: str = name) -> None:
            real_clone(seed_tree, target, timeout=timeout)
            (target / fname).write_text("leaked\n", encoding="utf-8")

        monkeypatch.setattr(sc, "clone_tree", inject_stray)
        caplog.clear()
        wt = _wt(repo, f"f3-{name.replace('.', '-')}")
        with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
            dispatch_git.create_worktree(repo, wt, f"codex/f3-{name.replace('.', '-')}", c2, full_checkout=True)
        assert not (wt / name).exists() and any("checkout_dirty" in r.message for r in caplog.records)


def test_f4_post_checkout_hook_not_run_during_shared_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """F4: final shared checkout disables repository hooks so failing post-checkout never runs or triggers fallback."""
    repo, c1, c2, hook_log = _make_fixture_repo(tmp_path)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho ran >> '{hook_log}'\nexit 1\n", encoding="utf-8")
    os.chmod(hook, 0o700)
    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo, "state-f4")
    with caplog.at_level(logging.WARNING, logger=sc.LOGGER.name):
        _prepare(host, "f4-1", "1" * 31 + "a", "placed/f4-1", c1, c1)
        _prepare(host, "f4-2", "1" * 31 + "b", "placed/f4-2", c2, c1)
        dispatch_git.create_worktree(repo, _wt(repo, "f4-1"), "codex/f4-1", c1, full_checkout=True)
        wt2 = _wt(repo, "f4-2")
        dispatch_git.create_worktree(repo, wt2, "codex/f4-2", c2, full_checkout=True)
    assert not hook_log.exists() and not any("shared checkout fallback:" in r.message for r in caplog.records)
    assert _run_git(wt2, "rev-parse", "HEAD").stdout.strip() == c2


def test_f5_withheld_paths_use_plain_git_and_never_write_withheld_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F5: worktrees with withheld_paths skip shared cloning so withheld files never land in the job folder."""
    repo, _c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    monkeypatch.setattr(sc, "clone_tree", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("clone_tree must not run")))
    wt, seen_before_reset, real_dg_git = _wt(repo, "f5-withheld"), [], dispatch_git._git
    monkeypatch.setattr(
        dispatch_git, "_git",
        lambda w, *a, **kw: (seen_before_reset.append((wt / "withheld.txt").exists()) if "sparse-checkout" in a else None,
                             real_dg_git(w, *a, **kw))[1],
    )
    dispatch_git.create_worktree(repo, wt, "codex/f5-withheld", c2, full_checkout=False, withheld_paths=("withheld.txt",))
    assert seen_before_reset == [False] and not (wt / "withheld.txt").exists() and not (repo / ".git" / "dispatch-checkout-seed").exists()


def test_f6_placed_seed_build_does_not_hold_host_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F6: Host.prepare builds/acquires the seed outside the host lock so peer requests do not get busy."""
    repo, c1, c2, _ = _make_fixture_repo(tmp_path)
    _enable_simulated_reflink(monkeypatch)
    host = _make_host(tmp_path, repo, "state-f6", lock_timeout_s=2.0)
    build_entered, allow_build = threading.Event(), threading.Event()
    h2_outside, allow_h2 = threading.Event(), threading.Event()
    real_build, real_acq = sc._build_and_publish, sc.acquire_placed_seed

    def paused_build(*args: Any, **kwargs: Any) -> None:
        build_entered.set()
        assert allow_build.wait(timeout=15.0)
        real_build(*args, **kwargs)

    @contextmanager
    def gate_h2(*args: Any, **kwargs: Any) -> Iterator[tuple[Path, str] | None]:
        with real_acq(*args, **kwargs) as seed:
            h2_outside.set()
            assert allow_h2.wait(timeout=15.0)
            yield seed

    monkeypatch.setattr(sc, "_build_and_publish", paused_build)
    n1, n2 = "2" * 31 + "a", "2" * 31 + "b"
    h1, h2 = pl.run_hash("f6-1", n1), pl.run_hash("f6-2", n2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_prepare, host, "f6-1", n1, "placed/f6-1", c2, c1)
        assert build_entered.wait(timeout=15.0)
        # Host lock is free while h1 builds the seed; allow_build is not set until after list() returns.
        assert h1 in host.list()["runs"]
        allow_build.set()
        checkout1, reply1 = f1.result(timeout=15.0)
        monkeypatch.setattr(sc, "_build_and_publish", real_build)
        monkeypatch.setattr(sc, "acquire_placed_seed", gate_h2)
        f2 = pool.submit(_prepare, host, "f6-2", n2, "placed/f6-2", c2, c1)
        assert h2_outside.wait(timeout=15.0)
        host.release(h2, keep=False)
        allow_h2.set()
        with pytest.raises(hs.Refusal) as exc_info:
            f2.result(timeout=15.0)
    assert reply1["report"]["head"] == c2 and exc_info.value.code == "released"
    assert not (host.run_dir(h2) / "checkout").exists() and _run_git(checkout1, "status", "--porcelain").stdout == ""


def test_f7_supports_reflink_and_non_reflink_tests_are_fs_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """F7: supports_reflink maps ioctl outcomes cleanly and non-reflink tests pass even when host FS simulates XFS."""
    monkeypatch.setattr(sc.fcntl, "ioctl", lambda *_a: 0)
    assert sc.supports_reflink(tmp_path) is True
    for name, fn in (
        ("ext4", test_ext4_git_calls_unchanged_for_hands_serve_and_create_worktree),
        ("fb", lambda d, mp: test_no_reflink_support_falls_back_once_with_log(d, mp, caplog)),
    ):
        sub = tmp_path / name
        sub.mkdir()
        with monkeypatch.context() as mp:
            fn(sub, mp)

    def fail_ioctl(*_a: Any) -> int:
        raise OSError(errno.EOPNOTSUPP, "not supported")

    monkeypatch.setattr(sc.fcntl, "ioctl", fail_ioctl)
    assert sc.supports_reflink(tmp_path) is False
