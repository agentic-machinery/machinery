"""Dispatch worktrees share one content-addressed store of site dependencies and stay isolated."""

import errno
import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from lu_machinery.dispatcher import site_deps


def npm(*args, cwd, home):
    env = {**os.environ, "HOME": str(home), "npm_config_cache": str(home / "npm-cache"),
           "npm_config_userconfig": str(home / "user.npmrc"), "npm_config_globalconfig": str(home / "global.npmrc")}
    return subprocess.run(["npm", *args, "--no-audit", "--no-fund", "--offline"], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True, timeout=60)


@pytest.fixture(scope="module")
def packed_site(tmp_path_factory):
    """A locked site that installs one local tarball with a bin script. Real npm: what it does to a linked tree counts."""
    root = tmp_path_factory.mktemp("packed-site")
    package = root / "pkg"
    (package / "bin").mkdir(parents=True)
    # The install script records an ambient variable to show what the install could see.
    seen = "require('fs').writeFileSync('seen', process.env.AMBIENT_INSTALL_INPUT || 'none')"
    (package / "package.json").write_text(json.dumps({
        "name": "localdep", "version": "1.0.0", "bin": "bin/run.js", "scripts": {"postinstall": f'node -e "{seen}"'},
    }))
    (package / "bin/run.js").write_text("#!/usr/bin/env node\nconsole.log('one')\n")
    (package / "bin/run.js").chmod(0o755)
    (package / "index.js").write_text("module.exports = 'one'\n")
    site = root / "site"
    site.mkdir()
    tarball = npm("pack", str(package), "--pack-destination", str(site), cwd=site, home=root).stdout.split()[-1]
    (site / "package.json").write_text(json.dumps(
        {"name": "fixture", "version": "1.0.0", "dependencies": {"localdep": f"file:./{tarball}"}}))
    npm("install", "--package-lock-only", cwd=site, home=root)
    return site


@pytest.fixture
def repo(tmp_path, monkeypatch, packed_site):
    for name, value in {"HOME": tmp_path, "NPM_CACHE": tmp_path / "npm-cache",
                        site_deps.STORE_ENV: tmp_path / "store"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv(site_deps.DISABLE_ENV, raising=False)
    root = tmp_path / "repo"
    shutil.copytree(packed_site, root / "site")
    return root


def worktree(tmp_path, repo, name):
    target = tmp_path / name
    shutil.copytree(repo / "site", target / "site")
    return target


def test_worktrees_share_files_but_keep_separate_real_installs(tmp_path, repo):
    first, second = worktree(tmp_path, repo, "a"), worktree(tmp_path, repo, "b")
    assert site_deps.ensure(repo, first)["state"] == "installed"
    assert site_deps.ensure(repo, second)["state"] == "installed"
    for tree in (first, second):
        modules = tree / "site/node_modules"
        assert modules.is_dir() and not modules.is_symlink()
        assert not any(p.is_symlink() and not p.resolve().is_relative_to(modules.resolve())
                       for p in modules.rglob("*"))
    shared = "node_modules/localdep/index.js"
    one, two = ((tree / "site" / shared).stat() for tree in (first, second))
    assert (one.st_ino, one.st_nlink) == (two.st_ino, 3)
    assert not one.st_mode & stat.S_IWUSR
    assert (first / "site/node_modules/localdep/bin/run.js").stat().st_mode & stat.S_IXUSR
    assert (first / "site/node_modules/.bin/localdep").readlink() == Path("../localdep/bin/run.js")
    assert site_deps.status(repo)["blobs"] >= 3


def test_replacing_a_worktree_install_leaves_store_and_other_worktrees_intact(tmp_path, repo):
    first, second = worktree(tmp_path, repo, "a"), worktree(tmp_path, repo, "b")
    site_deps.ensure(repo, first)
    site_deps.ensure(repo, second)
    blob = next((tmp_path / "store/blobs").glob("*/*"))
    before = blob.read_bytes(), blob.stat().st_ino
    with pytest.raises(PermissionError):
        (second / "site/node_modules/localdep/index.js").write_text("changed")
    npm("ci", "--ignore-scripts", cwd=first / "site", home=tmp_path)
    shutil.rmtree(second / "site/node_modules")
    assert (blob.read_bytes(), blob.stat().st_ino) == before
    assert blob.stat().st_nlink == 1
    assert (first / "site/node_modules/localdep/index.js").read_text() == "module.exports = 'one'\n"


def test_store_file_with_a_changed_mode_is_replaced(tmp_path, repo):
    first, second = worktree(tmp_path, repo, "a"), worktree(tmp_path, repo, "b")
    site_deps.ensure(repo, first)
    shared = first / "site/node_modules/localdep/index.js"
    shared.chmod(0o755)
    site_deps.ensure(repo, second)
    fresh = (second / "site/node_modules/localdep/index.js").stat()
    assert stat.S_IMODE(fresh.st_mode) == 0o444 and fresh.st_ino != shared.stat().st_ino


def test_altered_store_file_is_not_reused_by_a_new_key(tmp_path, repo):
    first, second = worktree(tmp_path, repo, "a"), worktree(tmp_path, repo, "b")
    site_deps.ensure(repo, first)
    shared = first / "site/node_modules/localdep/index.js"
    shared.chmod(0o644)
    shared.write_text("module.exports = 'two'\n")  # same size as the original
    package = json.loads((second / "site/package.json").read_text())
    (second / "site/package.json").write_text(json.dumps({**package, "description": "second key"}))
    assert site_deps.ensure(repo, second)["state"] == "installed"
    assert (second / "site/node_modules/localdep/index.js").read_text() == "module.exports = 'one'\n"


def test_detached_files_can_be_edited_without_touching_the_store_or_siblings(tmp_path, repo):
    first, second = worktree(tmp_path, repo, "a"), worktree(tmp_path, repo, "b")
    site_deps.ensure(repo, first)
    site_deps.ensure(repo, second)
    with pytest.raises(ValueError, match="is not inside"):
        site_deps.detach(first, ["../outside"])
    assert site_deps.detach(first, ["localdep"])["detached"] >= 2
    edited = first / "site/node_modules/localdep/index.js"
    assert edited.stat().st_nlink == 1 and edited.stat().st_mode & stat.S_IWUSR
    edited.write_text("module.exports = 'patched'\n")
    (first / "site/node_modules/localdep/bin/run.js").chmod(0o700)
    assert (second / "site/node_modules/localdep/index.js").read_text() == "module.exports = 'one'\n"
    assert (second / "site/node_modules/localdep/bin/run.js").stat().st_mode & 0o777 == 0o555
    assert site_deps.detach(first)["detached"] == 0  # nothing left to detach
    assert site_deps.detach(second)["detached"] > 0  # the whole install, no paths given
    assert (second / "site/node_modules/localdep/index.js").stat().st_nlink == 1
    assert site_deps._altered(site_deps.store_root(repo), next((tmp_path / "store/trees").glob("*.json"))) is None


def test_store_file_edited_in_place_never_reaches_a_new_worktree(tmp_path, repo):
    first, second = worktree(tmp_path, repo, "a"), worktree(tmp_path, repo, "b")
    site_deps.ensure(repo, first)
    edited = first / "site/node_modules/localdep/index.js"
    edited.chmod(0o644)
    edited.write_text("module.exports = 'tampered'\n")
    assert site_deps.ensure(repo, second)["state"] == "installed"
    assert (second / "site/node_modules/localdep/index.js").read_text() == "module.exports = 'one'\n"
    assert (second / "site/node_modules/localdep/index.js").stat().st_ino != edited.stat().st_ino


def test_tree_linking_outside_itself_is_not_shared(tmp_path):
    modules = tmp_path / "node_modules"
    modules.mkdir()
    (modules / "escape").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(site_deps.NotCacheable):
        site_deps._ingest(tmp_path / "store", modules)


def test_provision_never_fails_creation(tmp_path, repo, monkeypatch):
    target = worktree(tmp_path, repo, "a")
    monkeypatch.setattr(site_deps, "populate", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    site_deps.provision(repo, target)
    assert not (target / "site/node_modules").exists()
    assert not list((target / "site").glob("node_modules.tmp-*"))


def test_existing_install_and_disabled_hook_are_left_alone(tmp_path, repo, monkeypatch):
    target = worktree(tmp_path, repo, "a")
    (target / "site/node_modules").mkdir()
    (target / "site/node_modules/own").write_text("kept")
    assert site_deps.ensure(repo, target)["state"] == "present"
    assert (target / "site/node_modules/own").read_text() == "kept"
    shutil.rmtree(target / "site/node_modules")
    monkeypatch.setenv(site_deps.DISABLE_ENV, "off")
    assert site_deps.ensure(repo, target)["state"] == "skipped"
    assert not (target / "site/node_modules").exists()
    assert site_deps.ensure(repo, tmp_path / "no-site")["state"] == "skipped"


def test_prune_keeps_what_trees_and_worktrees_use(tmp_path, repo):
    target = worktree(tmp_path, repo, "a")
    site_deps.ensure(repo, target)
    store = site_deps.store_root(repo)
    stray = store / "blobs/zz/stray"
    stray.parent.mkdir(parents=True)
    stray.write_text("unused")
    used = next(path for path in (target / "site/node_modules").rglob("index.js"))
    assert site_deps.prune(repo)["blobs"] == 1
    assert not stray.exists() and used.read_text() == "module.exports = 'one'\n"
    tree = next((store / "trees").glob("*.json"))
    os.utime(tree, (1, 1))
    other = store / "trees" / "other.json"
    other.write_text(json.dumps({"entries": []}))
    assert site_deps.prune(repo, keep=1)["trees"] == 1
    assert not tree.exists() and used.read_text() == "module.exports = 'one'\n"


def _seed_store_tree(repo: Path) -> tuple[Path, str]:
    store = site_deps.store_root(repo)
    blobs = {
        "a" * 64: (b"module.exports = 'one'\n", 0o444),
        "b" * 64 + "x": (b"#!/bin/sh\necho ok\n", 0o555),
        "c" * 64: (b'{"lockfileVersion":3,"packages":{}}\n', 0o444),
    }
    for name, (data, mode) in blobs.items():
        path = store / "blobs" / name[:2] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    key = "f" * 64
    manifest = store / "trees" / f"{key}.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"entries": [
        ["d", "pkg"],
        ["d", "pkg/bin"],
        ["f", "pkg/index.js", "a" * 64],
        ["f", "pkg/bin/run.sh", "b" * 64 + "x"],
        ["c", ".package-lock.json", "c" * 64],
        ["l", "pkg/alias.js", "index.js"],
    ]}))
    return store, key


def test_materialize_across_mounts_publishes_complete_tree_and_probes_ficlone(tmp_path, monkeypatch):
    """Defect class: cross-mount materialize fails with EXDEV when repo and worktree sit on different mounts."""
    shm = Path("/dev/shm")
    if not shm.is_dir() or os.stat(shm).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("/dev/shm is not a distinct mount")
    monkeypatch.delenv(site_deps.STORE_ENV, raising=False)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    _, key = _seed_store_tree(repo)

    with tempfile.TemporaryDirectory(prefix="site-deps-xdev-", dir=shm) as shm_dir:
        shm_root = Path(shm_dir)
        wt = shm_root / "wt"
        (wt / ".git").mkdir(parents=True)
        site = wt / "site"
        site.mkdir()

        ficlone_calls: list[int] = []
        real_ioctl = fcntl.ioctl

        def spy_ioctl(fd, request, arg=0, *rest):
            if request == 0x40049409:
                ficlone_calls.append(request)
            return real_ioctl(fd, request, arg, *rest)

        monkeypatch.setattr(fcntl, "ioctl", spy_ioctl)
        result = site_deps.materialize(repo, site, key)
        assert result == {"state": "installed", "linked": 0, "copied": 3}
        assert len(ficlone_calls) == 1  # probed once, then disabled after EXDEV
        modules = site / "node_modules"
        assert (modules / "pkg/index.js").read_text() == "module.exports = 'one'\n"
        assert stat.S_IMODE((modules / "pkg/index.js").stat().st_mode) == 0o600
        assert stat.S_IMODE((modules / "pkg/bin/run.sh").stat().st_mode) == 0o700
        assert (modules / ".package-lock.json").read_text().startswith('{"lockfileVersion":3')
        assert (modules / "pkg/alias.js").readlink() == Path("index.js")
        assert list(shm_root.iterdir()) == [wt]
        assert set(site.iterdir()) == {modules}
        assert not list((repo / ".git").rglob("materialize-*"))

        # Interrupted build leaves neither node_modules nor staging residue.
        wt2 = shm_root / "wt2"
        (wt2 / ".git").mkdir(parents=True)
        site2 = wt2 / "site"
        site2.mkdir()
        monkeypatch.setattr(shutil, "copy2", lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")))
        with pytest.raises(OSError, match="disk full") as exc:
            site_deps.materialize(repo, site2, key)
        assert exc.value.errno == errno.ENOSPC
        assert not (site2 / "node_modules").exists()
        assert list(site2.iterdir()) == []
        assert set(shm_root.iterdir()) == {wt, wt2}


def test_materialize_uses_ficlone_across_same_device_different_mounts(tmp_path, monkeypatch):
    """Defect class: two mounts of one XFS partition share st_dev; materialize must detect mnt_id and use FICLONE."""
    monkeypatch.delenv(site_deps.STORE_ENV, raising=False)
    repo = tmp_path / "home" / "repo"
    (repo / ".git").mkdir(parents=True)
    _, key = _seed_store_tree(repo)
    hands_run = tmp_path / "hands" / "run1"
    wt = hands_run / "checkout"
    (wt / ".git").mkdir(parents=True)
    site = wt / "site"
    site.mkdir()

    home_anchor = (tmp_path / "home").resolve()
    real_fd_mount_id = site_deps._fd_mount_id

    def split_mount_id(fd: int) -> int | None:
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        return 101 if target.is_relative_to(home_anchor) else 202

    monkeypatch.setattr(site_deps, "_fd_mount_id", split_mount_id)
    assert real_fd_mount_id is not None

    cloned = 0

    def fake_ficlone(dst_fd: int, request: int, src_fd: int = 0):
        nonlocal cloned
        assert request == 0x40049409
        data = os.pread(src_fd, 1024 * 1024, 0)
        os.pwrite(dst_fd, data, 0)
        cloned += 1
        return 0

    monkeypatch.setattr(fcntl, "ioctl", fake_ficlone)
    monkeypatch.setattr(shutil, "copy2", lambda *_a, **_k: pytest.fail("copy2 must not run when FICLONE succeeds"))
    monkeypatch.setattr(os, "link", lambda *_a, **_k: pytest.fail("os.link must not run across different mounts"))

    result = site_deps.materialize(repo, site, key)
    assert result == {"state": "installed", "linked": 0, "copied": 3}
    assert cloned == 3
    assert (site / "node_modules/pkg/index.js").read_text() == "module.exports = 'one'\n"
    assert stat.S_IMODE((site / "node_modules/pkg/bin/run.sh").stat().st_mode) == 0o700
    assert list(hands_run.iterdir()) == [wt]


@pytest.mark.parametrize("after", [False, True])
def test_killed_cross_mount_materialization_leaves_checkout_clean(tmp_path, after):
    """Defect class: SIGKILL during cross-mount materialize strands half-built staging inside the checkout."""
    shm = Path("/dev/shm")
    if not shm.is_dir() or os.stat(shm).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("/dev/shm is not a distinct mount")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    _, key = _seed_store_tree(repo)

    with tempfile.TemporaryDirectory(prefix="site-deps-kill-", dir=shm) as shm_dir:
        wt = Path(shm_dir) / "checkout"
        (wt / ".git").mkdir(parents=True)
        site = wt / "site"
        site.mkdir()
        probe = (
            "import os, signal, sys; from pathlib import Path; "
            "from lu_machinery.dispatcher import site_deps; "
            "orig = os.rename; after = sys.argv[4] == 'True'\n"
            "def fault(src, dst, *a, **k):\n"
            "    if not after: os.kill(os.getpid(), signal.SIGKILL)\n"
            "    res = orig(src, dst, *a, **k)\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return res\n"
            "os.rename = fault\n"
            "site_deps.materialize(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe, str(repo), str(site), key, str(after)],
            env={k: v for k, v in os.environ.items() if k != site_deps.STORE_ENV},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == -signal.SIGKILL, proc.stderr
        assert set(wt.iterdir()) == {wt / ".git", site}
        if after:
            assert set(site.iterdir()) == {site / "node_modules"}
            assert (site / "node_modules/pkg/index.js").read_text() == "module.exports = 'one'\n"
        else:
            assert not (site / "node_modules").exists()
            assert list(site.iterdir()) == []
        assert not list((repo / ".git").rglob("materialize-*"))


def test_materialize_ficlone_fallback_and_fatal_errors(tmp_path, monkeypatch):
    """Defect class: EPERM/EACCES/ETXTBSY from FICLONE aborts materialize instead of falling back to copy,
    or ENOSPC/EDQUOT/read errors are swallowed instead of failing."""
    monkeypatch.delenv(site_deps.STORE_ENV, raising=False)
    repo = tmp_path / "home" / "repo"
    (repo / ".git").mkdir(parents=True)
    store, key = _seed_store_tree(repo)
    home_anchor = (tmp_path / "home").resolve()

    def split_mount_id(fd: int) -> int | None:
        return 101 if Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(home_anchor) else 202

    monkeypatch.setattr(site_deps, "_fd_mount_id", split_mount_id)

    for fallback_errno in (errno.EPERM, errno.EACCES, errno.ETXTBSY):
        run_dir = tmp_path / "runs" / f"fallback-{fallback_errno}"
        wt = run_dir / "checkout"
        (wt / ".git").mkdir(parents=True)
        site = wt / "site"
        site.mkdir()
        calls = 0

        def deny_ficlone(_dst_fd: int, request: int, _src_fd: int = 0, _err: int = fallback_errno):
            nonlocal calls
            assert request == 0x40049409
            calls += 1
            raise OSError(_err, os.strerror(_err))

        with monkeypatch.context() as mp:
            mp.setattr(fcntl, "ioctl", deny_ficlone)
            result = site_deps.materialize(repo, site, key)
        assert result == {"state": "installed", "linked": 0, "copied": 3}
        assert calls == 1  # probed once, then disabled for remaining files
        assert (site / "node_modules/pkg/index.js").read_text() == "module.exports = 'one'\n"
        assert stat.S_IMODE((site / "node_modules/pkg/bin/run.sh").stat().st_mode) == 0o700
        assert list(run_dir.iterdir()) == [wt]
        assert set(site.iterdir()) == {site / "node_modules"}

    for fatal_errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO):
        run_dir = tmp_path / "runs" / f"fatal-{fatal_errno}"
        wt = run_dir / "checkout"
        (wt / ".git").mkdir(parents=True)
        site = wt / "site"
        site.mkdir()

        def fail_ficlone(_dst_fd: int, request: int, _src_fd: int = 0, _err: int = fatal_errno):
            assert request == 0x40049409
            raise OSError(_err, os.strerror(_err))

        with monkeypatch.context() as mp:
            mp.setattr(fcntl, "ioctl", fail_ficlone)
            with pytest.raises(OSError, match=os.strerror(fatal_errno)) as exc:
                site_deps.materialize(repo, site, key)
        assert exc.value.errno == fatal_errno
        assert not (site / "node_modules").exists()
        assert list(site.iterdir()) == []
        assert list(run_dir.iterdir()) == [wt]

    # A read error opening the store blob must stop immediately rather than falling back.
    read_run = tmp_path / "runs" / "fatal-read"
    read_wt = read_run / "checkout"
    (read_wt / ".git").mkdir(parents=True)
    read_site = read_wt / "site"
    read_site.mkdir()
    real_open = os.open
    blocked_blob = str(store / "blobs" / "aa" / ("a" * 64))

    def fail_blob_open(path, flags, *args, **kwargs):
        if str(path) == blocked_blob:
            raise PermissionError(errno.EACCES, "cannot read blob", path)
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "open", fail_blob_open)
        with pytest.raises(PermissionError) as exc:
            site_deps.materialize(repo, read_site, key)
    assert exc.value.errno == errno.EACCES
    assert not (read_site / "node_modules").exists()
    assert list(read_site.iterdir()) == []
    assert list(read_run.iterdir()) == [read_wt]
