"""Placed runs at a site lock between the registered clone and today's main (#3170)."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV
from lu_machinery.dispatcher import hands_serve as hs
from lu_machinery.dispatcher import hands_ssh, site_deps, worker, write_boundary
from tests.conftest import HOST_BINDING_ENV_VARS
from tests.dispatcher.conftest import CURRENT_SOL
from tests.dispatcher.test_hands_ssh import FAKE_NPM, NONCE, ORIGIN, TASK, H, PeerHost


@pytest.fixture
def history(tmp_path, monkeypatch):
    for key in (*HOST_BINDING_ENV_VARS, site_deps.STORE_ENV, "NPM_CACHE", "AGENT_ORIGINAL_PATH"):
        monkeypatch.delenv(key, raising=False)
    for key in (write_boundary.PLACEMENT_HOST_CONTEXT_ENV, hs.MONITOR_HOST_ID_ENV, PRODUCT_ROOT_ENV):
        monkeypatch.setenv(key, "")
    peer = PeerHost(tmp_path / "peer", monkeypatch)
    for tool, body in (("npm", FAKE_NPM), ("node", "")):
        script = peer.root / "bin" / tool
        script.write_text(f"#!{sys.executable} -I\n{body}")
        script.chmod(0o700)

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", peer.primary, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            text=True, timeout=60).strip()

    (peer.primary / "package.json").write_text("{}")
    (peer.primary / "package-lock.json").write_text('{"lockfileVersion":3,"packages":{}}')
    (peer.primary / "node_modules").mkdir()
    (peer.primary / "node_modules/.package-lock.json").write_text('{"packages":{}}')
    site = peer.primary / "site"
    site.mkdir()
    (site / "kit.tgz").write_text("archive")
    checksum = "sha512-" + base64.b64encode(hashlib.sha512(b"archive").digest()).decode()
    for version in ("1.0.0", "2.0.0", "3.0.0"):
        (site / "package.json").write_text(json.dumps({"version": version}))
        package = {"version": version, "resolved": "file:kit.tgz", "integrity": checksum}
        lock = {"lockfileVersion": 3, "packages": {"node_modules/kit": package}}
        (site / "package-lock.json").write_text(json.dumps(lock))
        git("add", "package*.json", "site")
        git("commit", "-qm", version)
    main = git("rev-parse", "HEAD")
    monkeypatch.setattr(peer.host, "_refresh_main", lambda *args: main)
    git("checkout", "-qb", "topic", "HEAD~1")
    (site / "kit.tgz").write_text("unreviewed")
    git("commit", "-qam", "branch archive must never be installed")
    peer.head = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach", "main~2")
    return peer, git


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_old_lock_reaches_provider_and_reuses_one_reviewed_install(history, monkeypatch, mode):
    peer, git = history
    installs = site_deps.store_root(peer.primary) / "npm-cache.installs"
    assert peer.host.check_can_run(ORIGIN, peer.head, mode) is None
    assert not installs.exists()
    request = {"version": 1, "task_id": TASK, "run_nonce": NONCE, "mode": mode, "agent": "codex",
               "model": CURRENT_SOL, "effort": "high", "provider": None, "claude_account": None,
               "codex_account": None, "recipient": None, "options": {"placement_github_networks": "192.0.2.0/24"},
               "hard_timeout": 600, "silence_timeout": 300, "initial_response_timeout": 300}
    started = peer.launch(1, inputs={"spec": json.dumps(request).encode(), "prompt": b"Hello"})
    monkeypatch.setenv("INVOCATION_ID", started["invocation_id"])
    seen = []

    def provider(*, worktree, blobs, **kwargs):
        seen.append((json.loads(blobs["spec"])["mode"], json.loads((worktree / package).read_text())["version"]))
        return 0

    package = "site/node_modules/kit/package.json"
    monkeypatch.setattr(worker, "run_placed_provider", provider)
    assert peer.host.exec(H, 1) == 0
    assert seen == [(mode, "2.0.0")]
    second = peer.root / "second"
    git("worktree", "add", "-q", "--detach", second, peer.head)
    peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, second)
    assert (second / package).samefile(peer.host.run_dir(H) / "checkout" / package)
    assert installs.read_text().split() == ["site"]


def test_changed_checksum_tells_placement_not_to_retry_this_head(history):
    peer, git = history
    git("checkout", "-q", "topic")
    path = peer.primary / "site/package-lock.json"
    lock = json.loads(path.read_text())
    lock["packages"]["node_modules/kit"]["integrity"] = "sha512-broken"
    path.write_text(json.dumps(lock))
    git("commit", "-qam", "broken checksum")
    broken = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach", "main~2")
    reason = peer.host.check_can_run(ORIGIN, broken, "read-only")
    assert reason and hands_ssh._REASON.fullmatch(reason)
    assert "checksum" in reason and "do not retry" in reason.lower()
    assert not (site_deps.store_root(peer.primary) / "npm-cache.installs").exists()


def test_placed_install_prunes_overflow_even_during_the_hourly_cooldown(history):
    peer, git = history
    store = site_deps.store_root(peer.primary)
    (store / "trees").mkdir(parents=True)
    for index in range(site_deps.KEEP_TREES):
        (store / "trees" / f"{index}.json").write_text('{"entries":[]}')
    site_deps.prune(peer.primary)
    checkout = peer.root / "fresh"
    git("worktree", "add", "-q", "--detach", checkout, "main")
    site_deps.provision_placed(peer.primary, checkout, checkout)
    assert site_deps.status(peer.primary)["trees"] <= site_deps.KEEP_TREES


def test_npm_integrity_failure_names_the_cause_without_exposing_npm_output(history, monkeypatch):
    peer, git = history
    checkout = peer.root / "current"
    git("worktree", "add", "-q", "--detach", checkout, "main")

    def bad_archive(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "npm", stderr="npm error code EINTEGRITY\nprivate details")

    monkeypatch.setattr(site_deps, "_run", bad_archive)
    with pytest.raises(hs.Refusal) as refusal:
        peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, checkout)
    reason = refusal.value.code
    assert "checksum" in reason and "do not retry" in reason.lower()
    assert "private" not in reason
    assert not (checkout / "site/node_modules").exists()


def test_root_lock_can_move_while_main_still_uses_the_same_site_lock(history, monkeypatch):
    """The last main commit with the requested site lock may already have the next root lock."""
    peer, git = history
    git("checkout", "-qb", "interleaved", "main~1")
    root = peer.primary / "package-lock.json"
    root.write_text('{"lockfileVersion":3,"packages":{"node_modules/root":{"version":"2.0.0"}}}')
    git("commit", "-qam", "pinned root")
    pinned = git("rev-parse", "HEAD")
    root.write_text('{"lockfileVersion":3,"packages":{"node_modules/root":{"version":"3.0.0"}}}')
    git("commit", "-qam", "later root")
    git("checkout", "main", "--", "site")
    git("commit", "-qm", "later site")
    main = git("rev-parse", "HEAD")
    monkeypatch.setattr(peer.host, "_refresh_main", lambda *args: main)
    git("checkout", "-q", "--detach", "main~2")
    assert peer.host.check_can_run(ORIGIN, pinned, "workspace-write") is None
    checkout = peer.root / "interleaved"
    git("worktree", "add", "-q", "--detach", checkout, pinned)
    peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, checkout)
    for name in ("node_modules/root/package.json", "site/node_modules/kit/package.json"):
        assert json.loads((checkout / name).read_text())["version"] == "2.0.0"


def test_pruning_a_fourth_tree_keeps_both_installs_just_used(history):
    """The oldest tree may be the shared root. Evicting it makes the next start run npm again."""
    peer, git = history
    (peer.primary / "node_modules").rename(peer.root / "unused")
    for name, revision in (("current", "main"), ("old", "topic"), ("clone", "main~2"), ("repeat", "main~2")):
        checkout = peer.root / name
        git("worktree", "add", "-q", "--detach", checkout, revision)
        peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, checkout)
    installs = site_deps.store_root(peer.primary) / "npm-cache.installs"
    assert installs.read_text().split() == ["main", "site", "site", "site"]


def test_placed_run_provisions_site_deps_across_mounts(history):
    """Defect class: placed checkout on another mount (/var/lib/machinery/hands vs /home) fails with EXDEV."""
    peer, git = history
    shm = Path("/dev/shm")
    if not shm.is_dir() or os.stat(shm).st_dev == os.stat(peer.primary).st_dev:
        pytest.skip("/dev/shm is not a distinct mount")
    with tempfile.TemporaryDirectory(prefix="hands-xdev-", dir=shm) as shm_dir:
        run_dir = Path(shm_dir) / "run1"
        run_dir.mkdir()
        checkout = run_dir / "checkout"
        git("worktree", "add", "-q", "--detach", checkout, "main")
        try:
            peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, checkout)
            assert json.loads((checkout / "site/node_modules/kit/package.json").read_text())["version"] == "3.0.0"
            assert (checkout / "node_modules/.package-lock.json").is_file()
            assert list(run_dir.iterdir()) == [checkout]
        finally:
            git("worktree", "remove", "--force", checkout)
