"""Step 0b C1: SSH hands for a peer server (card #2279). Each test names the defect class it fails for.

The SSH tests run an unprivileged ``sshd`` on loopback with throwaway keys made under ``tmp_path``; the key line is
the one ``hands_serve.authorized_key_line`` renders. The unit tests put fake ``systemd-run`` and ``systemctl`` first
on ``PATH``; the fakes run the unit's real ``ExecStartPre`` (gate) and ``ExecStopPost`` (seal) commands.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lu_machinery import host_context
from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.agent_runtime.sources_read_only import SERVER_RELATIVE_PATH
from lu_machinery.common import git_credentials, test_slots
from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV, product_root, state_root
from lu_machinery.dispatcher import (
    cli,
    environment,
    hands_ssh,
    ownership,
    site_deps,
    store,
    task_inputs,
    worker,
    write_boundary,
)
from lu_machinery.dispatcher import hands_serve as hs
from lu_machinery.dispatcher import placement as pl
from lu_machinery.dispatcher.hands_ssh import HELLO_FIELDS, SshHands
from lu_machinery.dispatcher.providers import codex
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.review import model_catalog
from tests.agent_runtime.attempt_boundary_support import BOUND_ACCOUNT_UUID, _mock_selected_account_runtime
from tests.agent_runtime.test_claude_account_worker import _calls
from tests.agent_runtime.test_claude_account_worker import accounts as accounts
from tests.conftest import HOST_BINDING_ENV_VARS
from tests.dispatcher.conftest import CURRENT_SOL
from tests.dispatcher.test_placement_faults import World, finish, outputs
from tests.dispatcher.test_task_inputs import _clean_caller_env, _write_task
from tests.host_context.conftest import build_host_layout, installed_hook_env
from tests.wait_helpers import wait_until

TASK = "cto-test-run"
NONCE = "0123456789abcdef0123456789abcdef"
SERVER = "server2"
H = pl.run_hash(TASK, NONCE)
WHEEL = "ab" * 32
ORIGIN = "https://example.invalid/org/repo.git"
LOOPBACK = "127.0.0.1"


# ------------------------------------------------------------------------------------------- fake systemd

FAKE_SYSTEMD = """\
import json, os, pathlib, subprocess, sys, uuid

state = pathlib.Path(os.environ["FAKE_SYSTEMD_STATE"])
tool, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with open(state / "calls.jsonl", "a") as log:
    log.write(json.dumps([tool, *args]) + "\\n")
assert args[0] == "--user", args


def cgroup():
    for line in open("/proc/self/cgroup"):
        if line.startswith("0::/"):
            return pathlib.Path(os.environ["FAKE_CGROUP_ROOT"]) / line[4:].strip()


def unit_file(name):
    return state / "units" / (name + ".json")


def finish(name, env):
    # The main process is gone: systemd runs ExecStopPost, then the cgroup empties and --collect drops the unit.
    doc = json.loads(unit_file(name).read_text())
    subprocess.run(doc["props"]["ExecStopPost"].split(), env={**os.environ, "INVOCATION_ID": doc["invocation"], **env},
                   timeout=60)
    if doc["active"] == "active" and not (state / "hold-cgroup").exists():
        cgroup().rmdir()
    unit_file(name).unlink()


if tool == "systemd-run":
    split = args.index("--")
    options, main = args[1:split], args[split + 1:]
    if "--pipe" in options:  # a transient check: systemd-run passes its stdin and waits
        sys.exit(subprocess.run(main, timeout=60).returncode)
    unit = next(opt.split("=", 1)[1] for opt in options if opt.startswith("--unit="))
    props = dict(opt.split("=", 1)[1].split("=", 1) for opt in options if opt.startswith("--property="))
    doc = {"props": props, "main": main, "invocation": uuid.uuid4().hex, "active": "activating"}
    unit_file(unit).parent.mkdir(exist_ok=True)
    unit_file(unit).write_text(json.dumps(doc))
    env = {**os.environ, "INVOCATION_ID": doc["invocation"]}
    if subprocess.run(props["ExecStartPre"].split(), env=env, timeout=60).returncode != 0:
        finish(unit, {"SERVICE_RESULT": "exit-code"})  # the main process never started
        sys.exit(1)
    cgroup().mkdir(parents=True, exist_ok=True)
    unit_file(unit).write_text(json.dumps({**doc, "active": "active"}))
elif args[1] == "show":
    found = unit_file(args[-1]).exists()
    active = json.loads(unit_file(args[-1]).read_text())["active"] if found else "inactive"
    print("LoadState=" + ("loaded" if found else "not-found"))
    print("ActiveState=" + active)
elif args[1] == "stop":
    if not unit_file(args[2]).exists():
        sys.exit(5)
    finish(args[2], {"SERVICE_RESULT": "signal", "EXIT_CODE": "killed", "EXIT_STATUS": "TERM"})
elif args[1] == "x-main-exit":  # test-only: the provider's main process exits by itself
    finish(args[2], {"SERVICE_RESULT": "success", "EXIT_CODE": "exited", "EXIT_STATUS": args[3]})
else:
    sys.exit(f"fake systemd: unsupported {args}")
"""


class PeerHost:
    """One peer server under ``tmp_path``: settings, state root, a primary checkout, fake systemd on PATH."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, *, origin: str = ORIGIN) -> None:
        self.root = root
        self.origin = origin
        bin_dir, self.systemd = root / "bin", root / "systemd"
        self.cgroups = root / "cgroup"
        for directory in (bin_dir, self.systemd, self.cgroups):
            directory.mkdir(parents=True)
        for tool in ("systemd-run", "systemctl"):
            script = bin_dir / tool
            script.write_text(f"#!{sys.executable} -I\n{FAKE_SYSTEMD}", encoding="utf-8")
            script.chmod(0o700)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_SYSTEMD_STATE", str(self.systemd))
        monkeypatch.setenv("FAKE_CGROUP_ROOT", str(self.cgroups))
        self.primary = root / "primary"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.primary)]
        self.primary.mkdir()
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True, timeout=60)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True, timeout=60)
        subprocess.run([*git, "remote", "add", "origin", origin], check=True, timeout=60)
        self.head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                                   timeout=60).stdout.strip()
        state = root / "state"
        state.mkdir(mode=0o700)
        self.settings_path = root / "settings.json"
        self.settings_path.write_text(json.dumps({
            "server": SERVER, "state_root": str(state), "wheel_sha256": WHEEL,
            "repositories": {origin: str(self.primary)}, "cgroup_root": str(self.cgroups),
        }), encoding="utf-8")
        self.host = hs.Host(hs.ServeSettings.load(self.settings_path), self.settings_path)

    def call(self, verb: str, stdin: bytes = b"", **fields: Any) -> tuple[dict[str, Any], bytes]:
        out = io.BytesIO()
        hs.serve(self.host, json.dumps({"v": 1, "verb": verb, **fields}), io.BytesIO(stdin), out)
        line, _, data = out.getvalue().partition(b"\n")
        return json.loads(line), data

    def calls(self) -> list[list[str]]:
        path = self.systemd / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def launch(self, n: int, *, inputs: dict[str, bytes]) -> dict[str, Any]:
        """Prepare, upload ``inputs`` and start launch ``n`` with the digest main would send."""
        spec = {"branch": "review/x", "origin_url": self.origin, "head": self.head, "base": self.head}
        prepared, _ = self.call("prepare", h=H, task_id=TASK, nonce=NONCE, spec=spec)
        assert prepared["ok"], prepared
        pl.check_prepare(prepared["report"], spec)
        digests = {}
        for name, data in inputs.items():
            digests[name] = hashlib.sha256(data).hexdigest()
            put, _ = self.call("put", data, h=H, name=name, sha256=digests[name], total=len(data), offset=0,
                               length=len(data))
            assert put == {"ok": True, "committed": len(data)}
        digest = pl.launch_digest(TASK, NONCE, SERVER, n, hs.inputs_digest(digests))
        return self.call("start", h=H, n=n, launch_digest=digest)[0]

    def main_exits(self, n: int, status: int) -> None:
        subprocess.run([str(self.root / "bin" / "systemctl"), "--user", "x-main-exit", pl.unit_name(H, n),
                        str(status)], check=True, timeout=60)

    def seal_step(self, n: int, env: dict[str, str]) -> int:
        """Run the unit's seal command as systemd would, with ``env`` as the service manager's variables."""
        return subprocess.run([sys.executable, "-I", "-m", "lu_machinery.dispatcher.hands_serve", "--settings",
                               str(self.settings_path), "seal", H, str(n)], env={**os.environ, **env},
                              timeout=60).returncode


@pytest.fixture
def peer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PeerHost:
    return PeerHost(tmp_path / "peer", monkeypatch)


def test_a_check_loads_only_the_modules_it_needs(peer: PeerHost) -> None:
    """#3233 (defect class: an import added for one verb is paid by every ``check``, which main sends for each placed
    worker every few seconds): the whole forced command, as sshd starts it, loads no other part of the package."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    request = json.dumps({"v": 1, "verb": "check", "h": H})
    done = subprocess.run(
        [sys.executable, "-I", "-X", "importtime", "-m", "lu_machinery.dispatcher.hands_serve", "--settings",
         str(peer.settings_path)], env={**os.environ, "SSH_ORIGINAL_COMMAND": request}, capture_output=True, text=True,
        check=True, timeout=60)
    assert json.loads(done.stdout)["launches"]["1"]["loaded"] is True
    loaded = {line.rpartition("|")[2].strip() for line in done.stderr.splitlines() if line.startswith("import time:")}
    assert {name for name in loaded if name.startswith("lu_machinery.")} == {
        "lu_machinery.common", "lu_machinery.common.json_depth", "lu_machinery.dispatcher",
        "lu_machinery.dispatcher.placement_base"}


@pytest.mark.parametrize("case", [
    "write", "read-only", "missing", "stale", "symlink", "wrong_version", "bad_link", "linked_scope", "linked_bin",
])
def test_placed_site_packages_at_provider_start(peer, monkeypatch, case, capsys):
    """Mode-dependent environment drift: a read-only or write provider starts without locked browser packages.

    Defect class: ``can_run`` drifts from ``exec``, so main places a run this server then refuses (#3162). A bad
    checkout (not a bad primary) can only appear after placement, so ``can_run`` accepts those cases."""
    for key in (*HOST_BINDING_ENV_VARS, "LEARN_UKRAINIAN_DEP_STORE"):
        monkeypatch.delenv(key, raising=False)
    for key in (write_boundary.PLACEMENT_HOST_CONTEXT_ENV, hs.MONITOR_HOST_ID_ENV, PRODUCT_ROOT_ENV):
        monkeypatch.setenv(key, "")
    git = ["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for subdir, package in ((".", "puppeteer"), ("site", "playwright")):
        project = peer.primary / subdir
        modules = project / "node_modules"
        (modules / package).mkdir(parents=True)
        (modules / package / "package.json").write_text('{"version":"1.0.0"}')
        (modules / ".bin").mkdir()
        (modules / ".bin" / package).symlink_to(f"../{package}/package.json")
        packages = {f"node_modules/{package}": {"version": "1.0.0"}}
        if subdir == ".":
            (project / "packages/ui").mkdir(parents=True)
            (project / "packages/ui/package.json").write_text('{"name":"ui"}')
            (modules / "@scope").mkdir()
            (modules / "@scope/ui").symlink_to("../../packages/ui")
            (modules / "puppeteer/.astro").write_text("package asset")
            packages["node_modules/@scope/ui"] = {"link": True, "resolved": "packages/ui"}
        (project / "package.json").write_text("{}")
        lock = json.dumps({"lockfileVersion": 3, "packages": packages})
        (project / "package-lock.json").write_text(lock)
        (modules / ".package-lock.json").write_text(lock)
    subprocess.run([*git, "add", "package*.json", "site/package*.json", "packages"], check=True, timeout=60)
    subprocess.run([*git, "commit", "-qm", "locked site"], check=True, timeout=60)
    peer.head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=60).strip()
    mode = "read-only" if case == "read-only" else "workspace-write"
    request = {"version": 1, "task_id": TASK, "run_nonce": NONCE, "mode": mode, "agent": "codex",
               "model": CURRENT_SOL, "effort": "high", "provider": None, "claude_account": None,
               "codex_account": None, "recipient": None, "options": {"placement_github_networks": "192.0.2.0/24"},
               "hard_timeout": 600, "silence_timeout": 300, "initial_response_timeout": 300}
    started = peer.launch(1, inputs={"spec": json.dumps(request).encode(), "prompt": b"Hello"})
    monkeypatch.setenv("INVOCATION_ID", started["invocation_id"])
    checkout = peer.host.run_dir(H) / "checkout"
    if case == "write":
        alias = peer.root / "alias"
        alias.symlink_to(peer.root)
        monkeypatch.setenv("LEARN_UKRAINIAN_DEP_STORE", str(alias / "store"))
    elif case in {"linked_scope", "linked_bin"}:
        existing = checkout / "node_modules"
        shutil.copytree(peer.primary / "node_modules", existing, symlinks=True)
        if case == "linked_scope":
            shutil.rmtree(existing / "@scope")
            (existing / "@scope").symlink_to(peer.primary / "node_modules/@scope")
        else:
            (existing / ".bin/puppeteer").unlink()
            (existing / ".bin/puppeteer").symlink_to(peer.primary / "node_modules/.bin/puppeteer")
    elif case == "missing":
        shutil.rmtree(peer.primary / "site/node_modules/playwright")
    elif case == "wrong_version":
        (peer.primary / "site/node_modules/playwright/package.json").write_text('{"version":"2.0.0"}')
    elif case == "stale":
        (peer.primary / "package-lock.json").write_text("{}")
    elif case == "symlink":
        (checkout / "site/node_modules").symlink_to(peer.primary / "site/node_modules")
    elif case == "bad_link":
        (peer.primary / "node_modules/@scope/ui").unlink()
        (peer.primary / "node_modules/@scope/ui").symlink_to(peer.primary / "packages/ui")

    answer, _ = peer.call("can_run", origin_url=ORIGIN, head=peer.head, mode=mode, push_gate=None, branch=None)
    refused = case in {"missing", "stale", "wrong_version", "bad_link"}
    assert answer == {"ok": True, "reason": "placed_site_deps_invalid" if refused else None}
    assert not list((peer.root / "state/probes").iterdir())

    def provider(*, worktree, blobs, **kwargs):
        assert worktree == checkout
        assert case in {"write", "read-only"}
        assert json.loads(blobs["spec"])["mode"] == mode
        for binary in ("node_modules/.bin/puppeteer", "site/node_modules/.bin/playwright"):
            installed = worktree / binary
            assert json.loads(installed.read_text()) == {"version": "1.0.0"}
            assert installed.resolve().is_relative_to(worktree)
            assert not installed.samefile(peer.primary / binary)
        assert (worktree / "node_modules/puppeteer/.astro").read_text() == "package asset"
        assert (worktree / "node_modules/@scope/ui").resolve(strict=True) == worktree / "packages/ui"
        return 0

    monkeypatch.setattr(worker, "run_placed_provider", provider)
    status = peer.host.exec(H, 1)
    if case not in {"write", "read-only"}:
        assert status == 2
        assert "placed_site_deps_invalid" in capsys.readouterr().err
    else:
        assert status == 0


FAKE_NPM = """
import json, os, pathlib, sys
assert sys.argv[1:3] == ["ci", "--ignore-scripts"], sys.argv
lock = json.loads(pathlib.Path("package-lock.json").read_text())
modules = pathlib.Path("node_modules")
modules.mkdir()
for name, entry in lock["packages"].items():
    if entry.get("link"):
        pathlib.Path(name).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(os.path.relpath(entry["resolved"], pathlib.Path(name).parent), name)
        continue
    if entry.get("resolved", "").startswith("file:"):
        assert pathlib.Path(entry["resolved"][5:]).read_text() == "archive"
    pathlib.Path(name).mkdir(parents=True)
    pathlib.Path(name, "package.json").write_text(json.dumps({"version": entry["version"]}))
(modules / ".package-lock.json").write_text(json.dumps(lock))
with open(os.environ["npm_config_cache"] + ".installs", "a") as log:
    log.write(os.path.basename(os.getcwd()) + "\\n")
"""


def test_site_packages_follow_mains_lock_when_the_registered_clone_is_behind(peer, monkeypatch, capsys):
    """Defect class (#3193): nothing updates the peer's clone, so each lock change on main refused every placed run.

    Only the origin's main commit supplies an install. A checkout with another lock is refused, before placement too."""
    for key in (*HOST_BINDING_ENV_VARS, "LEARN_UKRAINIAN_DEP_STORE", "NPM_CACHE", "AGENT_ORIGINAL_PATH"):
        monkeypatch.delenv(key, raising=False)
    for key in (write_boundary.PLACEMENT_HOST_CONTEXT_ENV, hs.MONITOR_HOST_ID_ENV, PRODUCT_ROOT_ENV):
        monkeypatch.setenv(key, "")
    for tool, body in (("npm", FAKE_NPM), ("node", "")):
        script = peer.root / "bin" / tool
        script.write_text(f"#!{sys.executable} -I\n{body}")
        script.chmod(0o700)
    git = ["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]

    def commit(version: str) -> str:
        for subdir, packages in ((".", {"node_modules/ui": {"link": True, "resolved": "packages/ui"}}),
                                 ("site", {"node_modules/kit": {"version": version, "resolved": "file:vendor/kit.tgz"}})):
            project = peer.primary / subdir
            project.mkdir(exist_ok=True)
            (project / "package.json").write_text(json.dumps({"v": version}))
            (project / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": packages}))
        for name, text in (("packages/ui/package.json", "{}"), ("site/vendor/kit.tgz", "archive")):
            (peer.primary / name).parent.mkdir(parents=True, exist_ok=True)
            (peer.primary / name).write_text(text)
        subprocess.run([*git, "add", "package*.json", "packages", "site"], check=True, timeout=60)
        subprocess.run([*git, "commit", "-qm", version], check=True, timeout=60)
        return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=60).strip()

    commit("1.0.0")  # the clone's checkout, with no install at all
    main, unreviewed = commit("2.0.0"), commit("3.0.0")
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", main], check=True, timeout=60)
    subprocess.run([*git, "reset", "-q", "--hard", "HEAD~2"], check=True, timeout=60)

    def can_run(head: str) -> object:
        return peer.call("can_run", origin_url=ORIGIN, head=head, mode="workspace-write", push_gate=None, branch=None)[0]["reason"]

    assert can_run(unreviewed) == "placed_site_deps_invalid"
    assert can_run(main) is None
    installs = site_deps.store_root(peer.primary).absolute() / "npm-cache.installs"
    assert not installs.exists()  # the check installs nothing

    for name in ("first", "second"):
        checkout = peer.root / name
        subprocess.run([*git, "worktree", "add", "-q", "--detach", str(checkout), main], check=True, timeout=60)
        peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, checkout)
        assert json.loads((checkout / "site/node_modules/kit/package.json").read_text()) == {"version": "2.0.0"}
        assert (checkout / "node_modules/ui").resolve(strict=True) == checkout / "packages/ui"
    assert installs.read_text().split() == ["main", "site"]  # one install per project and lock, then the store
    escape = peer.root / "escape"  # the store holds this lock's tree, but the workspace leaves the checkout (#3215 F8)
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(escape), main], check=True, timeout=60)
    shutil.rmtree(escape / "packages/ui")
    (escape / "packages/ui").symlink_to(peer.root, target_is_directory=True)
    with pytest.raises(hs.Refusal, match="placed_site_deps_invalid"):
        peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, escape)
    assert not (escape / "node_modules").exists()
    subprocess.run([*git, "-C", str(checkout), "checkout", "-q", "--force", unreviewed], check=True, timeout=60)
    with pytest.raises(hs.Refusal, match="placed_site_deps_invalid"):
        peer.host._site_dependencies(site_deps.provision_placed, peer.primary, ORIGIN, checkout)


def test_the_peer_refreshes_main_before_it_builds_a_review_environment(peer, monkeypatch):
    """Defect class (#3193): the peer compared a review's lock with the main commit of its last manual fetch, so
    each lock change on main read as ``review_test_environment_stale``."""
    origin = peer.root / "origin"
    subprocess.run(["git", "clone", "--quiet", "--no-local", str(peer.primary), str(origin)], check=True, timeout=60)
    git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (origin / "uv.lock").write_text("new")
    subprocess.run([*git, "add", "uv.lock"], check=True, timeout=60)
    subprocess.run([*git, "commit", "--quiet", "-m", "main moved"], check=True, timeout=60)
    moved = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=60).strip()
    real_popen, online = subprocess.Popen, [True]

    def local_transport(args: list[str], *positional: Any, **kwargs: Any) -> subprocess.Popen:
        if kwargs.get("start_new_session") and args[0] == "git":
            separator = args.index("--")
            args = [*args[:separator + 1], origin.as_uri() if online[0] else "file:///nonexistent", *args[separator + 2:]]
            kwargs["env"] = {**kwargs["env"], "GIT_ALLOW_PROTOCOL": "file"}
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", local_transport)
    seen = []

    def provision(primary: Path, deadline: float | None = None) -> None:
        seen.append(subprocess.check_output(["git", "-C", str(primary), "rev-parse", "refs/remotes/origin/main"],
                                            text=True, timeout=60).strip())
        raise worker.agy_sandbox.Refused("review_test_environment_unavailable: locked uv sync failed")

    monkeypatch.setattr(worker.agy_sandbox, "provision_primary_venv", provision)
    peer.host._repository_environment(peer.primary, ORIGIN, peer.primary)
    assert seen == []  # no Python project in the checkout
    peer.host._repository_environment(peer.primary, ORIGIN, origin)
    online[0] = False  # the last main it fetched stays the trusted one
    assert peer.host._refresh_main(peer.primary, ORIGIN) == moved
    with monkeypatch.context() as waited:  # another refresh held the lock until this one's time was over
        waited.setattr(type(peer.host), "_refresh_budget_s", 0)
        assert peer.host._refresh_main(peer.primary, ORIGIN) == moved
    (peer.primary / ".venv").mkdir()
    peer.host._repository_environment(peer.primary, ORIGIN, origin)
    assert seen == [moved]
    # Machinery's reviews build from main's lock whether or not its clone has a ``.venv`` (#3215 F12).
    subprocess.run(["git", "-C", str(peer.primary), "update-ref", "refs/remotes/origin/main", peer.head], check=True, timeout=60)
    online[0] = True
    peer.host._repository_environment(peer.primary, "https://github.com/agentic-machinery/machinery.git", origin)
    assert peer.host._refresh_main(peer.primary, ORIGIN, 0) == moved and seen == [moved]  # no time left: no fetch


def test_overlapping_refreshes_never_move_main_back(peer, monkeypatch):
    """Defect class (#3208 F3): a fetch that saw the older main finishes last and puts the peer's ref back."""
    tree = subprocess.check_output(["git", "-C", str(peer.primary), "rev-parse", "HEAD^{tree}"], text=True, timeout=60)
    new = subprocess.check_output(["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                   "commit-tree", "-p", peer.head, "-m", "new", tree.strip()], text=True, timeout=60).strip()
    second = threading.Thread(target=lambda: peer.host._refresh_main(peer.primary, ORIGIN))
    order = []

    def fetch(primary: Path, origin: str, commits: list[str], timeout: float, *, tips: list[str]) -> str:
        order.append(peer.head if not order else new)
        tips.append(order[-1])
        if len(order) == 1:
            second.start()  # main moves now, and another request refreshes it
            second.join(1)
        return "fetched"

    monkeypatch.setattr(hs, "_fetch_commits", fetch)
    peer.host._refresh_main(peer.primary, ORIGIN)
    second.join(60)
    assert order == [peer.head, new]
    assert subprocess.check_output(["git", "-C", str(peer.primary), "rev-parse", "refs/remotes/origin/main"],
                                   text=True, timeout=60).strip() == new


def test_one_failed_fetch_does_not_keep_main_behind(peer, monkeypatch):
    """Defect class (#3208 F7): a brief network failure left the older main, so a checkout with main's current site
    lock was refused before placement."""
    outcomes = ["commit_fetch_failed", "fetched"]

    def fetch(primary: Path, origin: str, commits: list[str], timeout: float, *, tips: list[str]) -> str:
        tips.extend([peer.head] if outcomes[0] == "fetched" else [])
        return outcomes.pop(0)

    monkeypatch.setattr(hs, "_fetch_commits", fetch)
    assert peer.host._refresh_main(peer.primary, ORIGIN) == peer.head
    outcomes += ["commit_fetch_failed"] * 3
    assert peer.host._refresh_main(peer.primary, ORIGIN) == peer.head  # the last main it fetched
    assert len(outcomes) == 1  # two attempts, then the probe goes on


def test_the_placement_probe_never_waits_for_a_slow_environment(peer, monkeypatch):
    """Defect class (#3208 F4): the probe's unit ends before a cold ``.venv`` is ready, so main lost the peer even for
    a write run, whose own unit has the time to make one."""
    (peer.primary / "uv.lock").write_text("lock")
    git = ["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "add", "uv.lock"], check=True, timeout=60)
    subprocess.run([*git, "commit", "-qm", "python"], check=True, timeout=60)
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=60).strip()
    budgets = []
    now = [1000.0]
    monkeypatch.setattr(hs, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]}))
    monkeypatch.setattr(hs, "_has_commit", lambda *args: False)

    def fetch(primary: Path, origin: str, commits: list[str], timeout: float, **kwargs: Any) -> str:
        # The peer has neither the task's commit nor an environment, and both fetches are slow (#3215 F9).
        now[0] += 50 if commits == [head] else min(timeout, 12)
        kwargs.get("tips", []).append(peer.head)
        return "fetched"

    monkeypatch.setattr(hs, "_fetch_commits", fetch)
    monkeypatch.setattr(worker.agy_sandbox, "provision_primary_venv", lambda primary, deadline: budgets.append(deadline))
    monkeypatch.setattr(worker.agy_sandbox, "_review_venv", lambda *args, **_: budgets.append(args[3]) or peer.primary)
    monkeypatch.setattr(worker.agy_sandbox, "_review_reads", lambda venv: ())
    assert peer.host.check_can_run(ORIGIN, head, "workspace-write") is None and budgets == []
    started = now[0]
    assert peer.host.check_can_run(ORIGIN, head, "read-only") is None
    # One deadline for every step, inside the unit's 60 s. The second fetch got only what the first one left.
    assert budgets == [now[0], now[0]]
    assert now[0] - started == pytest.approx(50)
    peer.host._repository_environment(peer.primary, ORIGIN, peer.primary)
    assert budgets[2] is None  # ``exec`` allows the whole installation time


def test_a_probe_that_reaches_its_time_limit_still_answers(peer, monkeypatch):
    """Defect class (#3215 F9): any slow step of the probe, a local read of the manifests too, left main without an
    answer. A probe that ends early without one is still unconfirmed."""
    now, elapsed = [1000.0], [0.0]
    monkeypatch.setattr(hs, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]}))
    limits = []

    def systemd(*argv: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        limits.extend(int(arg.rpartition("=")[2]) for arg in argv if "RuntimeMaxSec" in arg)
        now[0] += elapsed[0]
        return subprocess.CompletedProcess(argv, 1, "", "")  # systemd stopped the unit, or it crashed

    monkeypatch.setattr(peer.host, "_systemd", systemd)
    with pytest.raises(hs.NoAnswer, match="can_run_unconfirmed"):
        peer.host.can_run(ORIGIN, peer.head, "read-only")
    elapsed[0] = limits[0]
    assert peer.host.can_run(ORIGIN, peer.head, "read-only") == {"reason": "can_run_timeout"}
    assert limits[0] < peer.host.settings.systemd_timeout_s  # the unit ends before the call that waits for it
    monkeypatch.undo()

    def never_ends(argv: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(shutil, "which", lambda tool: tool)
    monkeypatch.setattr(subprocess, "run", never_ends)  # systemd is still stopping the unit when the wait is over
    assert peer.host.can_run(ORIGIN, peer.head, "read-only") == {"reason": "can_run_timeout"}


def test_peer_reports_a_missing_review_environment_before_placement(peer, tmp_path, monkeypatch):
    """Defect class: main places a read-only run on a peer whose write boundary refuses the repository (#3162)."""
    layout = build_host_layout(tmp_path / "host")
    layout.data["repos"]["kube-dojo"] = str(peer.primary)
    for name, value in installed_hook_env(layout).items():
        monkeypatch.setenv(name, value)
    git = ["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (peer.primary / "pyproject.toml").write_text("[project]\n")
    subprocess.run([*git, "add", "pyproject.toml"], check=True, timeout=60)
    subprocess.run([*git, "commit", "-qm", "python project"], check=True, timeout=60)
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=60).strip()
    # The peer's checkout can lag: only the commit under review still has the manifest.
    subprocess.run([*git, "reset", "-q", "--hard", "HEAD~1"], check=True, timeout=60)

    def reason(commit: str, mode: str) -> str | None:
        reply, _ = peer.call("can_run", origin_url=ORIGIN, head=commit, mode=mode, push_gate=None, branch=None)
        assert reply.pop("ok") is True
        return reply["reason"]

    missing = "review_test_environment_unavailable: primary .venv required"
    assert reason(head, "read-only") == missing and hands_ssh._REASON.fullmatch(missing)
    assert reason(head, "workspace-write") is None
    assert reason(peer.head, "read-only") is None
    # An interpreter outside the trusted installations: exec refuses it after placement.
    venv = peer.primary / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("")
    interpreter = tmp_path / "other/python"
    interpreter.parent.mkdir()
    shutil.copy2("/bin/sh", interpreter)
    (venv / "bin/python").symlink_to(interpreter)
    assert reason(head, "read-only") == "review_test_environment_unavailable"
    monkeypatch.setattr(hs, "_fetch_commits", lambda *_: "commit_missing")
    assert peer.host.check_can_run(ORIGIN, "0" * 40, "read-only") == "commit_missing"
    assert peer.call("can_run", origin_url="https://example.invalid/other.git", head=head, mode="read-only",
                     push_gate=None, branch=None)[0] == {
        "ok": False, "code": "origin_unknown"}


def test_the_peer_names_the_push_gate_its_checkout_would_lack(peer, tmp_path):
    """Defect class: a clone prepared without the repository's push gate accepts a write task (#2883)."""
    body = b"#!/bin/sh\nexit 0\n"
    gate = {"pre-push": hashlib.sha256(body).hexdigest()}

    def reason(push_gate, branch="claude/other"):
        reply, _ = peer.call("can_run", origin_url=ORIGIN, head=peer.head, mode="workspace-write",
                             push_gate=push_gate, branch=branch)
        return reply["reason"]

    missing = "push_gate_missing: pre-push"
    assert reason(gate) == missing and hands_ssh._REASON.fullmatch(missing)
    assert reason(None) is reason({}) is None
    hook = peer.primary / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(body)
    hook.chmod(0o755)
    assert reason(gate) is None
    # The clone runs the hook, and the checkout of this one branch would not.
    (tmp_path / "topic").write_text("[core]\n\thooksPath = /dev/null\n")
    subprocess.run(["git", "-C", str(peer.primary), "config", "includeIf.onbranch:claude/topic.path",
                    str(tmp_path / "topic")], check=True, timeout=60)
    assert reason(gate, "claude/topic") == missing and reason(gate) is None
    for bad in ({"push_gate": {"pre-push": "short"}, "branch": None}, {"push_gate": gate, "branch": "../x"}):
        assert peer.call("can_run", origin_url=ORIGIN, head=peer.head, mode="workspace-write", **bad)[0] == {
            "ok": False, "code": "request_invalid"}


def test_the_peer_check_runs_no_filter_an_unreviewed_commit_names(peer, tmp_path):
    """Defect class: reading an unreviewed commit runs a host command its ``.gitattributes`` picks, or writes
    outside the probe through a link (#3162)."""
    ran, outside, target = tmp_path / "ran", tmp_path / "outside", tmp_path / "export"
    outside.mkdir()
    target.mkdir()

    def git(*args, data=None):
        return subprocess.run(["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *args], input=data, check=True, capture_output=True, timeout=60).stdout.strip()

    git("config", "filter.host.smudge", f"touch {ran}; cat")
    blob = {text: git("hash-object", "-w", "--stdin", data=text).decode()
            for text in (b"* filter=host\n", b"{}\r\n", os.fsencode(outside))}
    attributes, manifest, link = blob.values()

    def commit(*rows):
        # mktree takes the malformed trees a hostile client can push.
        tree = git("mktree", data="".join(f"{row}\n" for row in rows).encode()).decode()
        return git("commit-tree", tree, "-m", "unreviewed").decode()

    inner = git("mktree", data=f"100644 blob {manifest}\tpackage.json\n".encode()).decode()
    head = commit(f"100644 blob {attributes}\t.gitattributes", f"100644 blob {manifest}\tpackage.json",
                  f"120000 blob {link}\tpackage-lock.json", f"040000 tree {inner}\tsite")
    hs._export_manifests(peer.primary, head, target)
    assert (target / "package.json").read_bytes() == (target / "site/package.json").read_bytes() == b"{}\r\n"
    assert os.readlink(target / "package-lock.json") == str(outside) and not ran.exists()

    linked = git("mktree", data=f"120000 blob {link}\tpackage.json\n".encode()).decode()
    deep = git("mktree", data=f"040000 tree {linked}\tsub\n".encode()).decode()
    site, plain = f"120000 blob {link}\tsite", f"100644 blob {manifest}\tpackage.json"
    for rows in ((site, f"040000 tree {inner}\tsite"), (site, f"040000 tree {linked}\tsite"),
                 (site, f"040000 tree {deep}\tsite"), (f"100644 blob {manifest}\tsite", f"040000 tree {inner}\tsite"),
                 (plain, plain), (f"120000 blob {link}\tpackage.json", plain), (site, site),
                 (f"040000 tree {inner}\t..",), (f"040000 tree {inner}\t.GIT",)):
        assert peer.host.check_can_run(ORIGIN, commit(*rows), "workspace-write") == "commit_unreadable", rows
    assert not list(outside.iterdir()) and not list((peer.root / "state/probes").iterdir())


def test_placed_exec_names_registered_clone_as_product_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """An installed placed worker has no implicit product and must use its registered clone."""
    launched_from: list[Path] = []
    context_source_env = "LU_PLACEMENT_HOST_CONTEXT_SOURCE"
    binding = build_host_layout(tmp_path / "host")
    durable_state = Path(binding.data["state_root"])
    prompt = tmp_path / "prompt"
    prompt.write_bytes(b"Review this public checkout.")
    sources_prompt = tmp_path / "sources-prompt"
    sources_prompt.write_bytes(b"Use mcp__sources__verify_words.")
    machinery = tmp_path / "machinery" / "primary"
    curriculum = tmp_path / "curriculum" / "primary"

    def launch_provider(*, worktree: Path, run_dir: Path, peer_state: Path, **_kwargs: Any) -> int:
        # Defect class: telemetry from a placed run falls back to main's identity instead of this server's.
        assert os.environ[hs.MONITOR_HOST_ID_ENV] == SERVER
        root = product_root()
        assert environment.canonical_host_roots(os.environ)[PRODUCT_ROOT_ENV] == str(root)
        assert state_root() == durable_state
        spec = TaskSpec(TASK, "codex", CURRENT_SOL, "high", "read-only", worktree, prompt, tmp_path / "final")
        invocation = codex.build(spec, environment.child_env(spec))
        assert context_source_env not in invocation.env
        launcher = write_boundary.launcher(
            spec, dataclasses.replace(invocation, argv=[sys.executable, *invocation.argv[1:]]),
            run_dir / ".task" / "task.json", placement_launch=1,
            placement_networks=("192.0.2.0/24",), placement_state=peer_state,
        )
        assert f"{context_source_env}={binding.file}" in launcher
        if root == machinery:
            assert "mcp_servers.sources.enabled=false" in invocation.argv
            with pytest.raises(ValueError, match="codex_sources_undeclared"):
                codex.build(dataclasses.replace(spec, prompt_file=sources_prompt), {})
        else:
            assert any(arg.startswith("mcp_servers.sources.enabled_tools=") for arg in invocation.argv)
        launched_from.append(root)
        return 0

    monkeypatch.setattr(worker, "run_placed_provider", launch_provider)
    repositories = {"https://github.com/agentic-machinery/machinery.git": machinery,
                    "https://github.com/learn-ukrainian/learn-ukrainian.github.io.git": curriculum}
    for origin, primary in repositories.items():
        with monkeypatch.context() as unit:
            unit.setenv(PRODUCT_ROOT_ENV, "")
            unit.setenv(context_source_env, "")
            unit.setenv(hs.MONITOR_HOST_ID_ENV, "")
            for name in HOST_BINDING_ENV_VARS:
                unit.delenv(name, raising=False)
            unit.setenv(host_context.CONTEXT_ENV, str(binding.file))
            unit.setenv("LU_PYTHON", str(binding.python))
            assert isinstance(host_context.load_host_context(role="state"), host_context.HostContext)
            peer = PeerHost(primary.parent, unit, origin=origin)
            if primary == curriculum:
                source = primary / SERVER_RELATIVE_PATH
                source.parent.mkdir(parents=True)
                shutil.copyfile(Path(__file__).parents[1] / "fixtures" / "product_tree" / SERVER_RELATIVE_PATH, source)
            settings = json.loads(peer.settings_path.read_text(encoding="utf-8"))
            settings["repositories"] = {url: str(path) for url, path in repositories.items()}
            peer.settings_path.write_text(json.dumps(settings), encoding="utf-8")
            peer.host = hs.Host(hs.ServeSettings.load(peer.settings_path), peer.settings_path)
            started = peer.launch(1, inputs={})
            assert started["ok"], started
            unit.setenv("INVOCATION_ID", started["invocation_id"])
            assert peer.host.exec(H, 1) == 0
            assert launched_from[-1] == primary

            # Dropping the registration after prepare must also prevent the existing run from launching.
            remaining = {url: path for url, path in repositories.items() if url != origin}
            unregistered = dataclasses.replace(peer.host.settings, repositories=remaining)
            assert hs.Host(unregistered, peer.settings_path).exec(H, 1) == 2
            assert "hands_serve: origin_unknown" in capsys.readouterr().err
    assert launched_from == list(repositories.values())


class _Spawned(Exception):
    """The placed launch reached its provider spawn; the test stops it there."""


def test_placed_claude_exec_opens_only_product_paths_its_registered_clone_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a placed Claude exec opens a product-owned path the peer's registered clone need not have.

    The run's product root is the peer's clone of its origin (#2333). The machinery fleet row declares no Sources
    server, so a placed Claude read-only exec must reach its provider without reading one (#2341). A declared server
    that is absent is an OSError, logged with a stable reason and the kind of path, never the path itself.
    """
    binding = build_host_layout(tmp_path / "host")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    fake_claude = tools / "claude"
    fake_claude.write_text(f"#!{sys.executable} -I\nimport sys\nif sys.argv[1:] == ['doctor']:\n"
                           "    print('Managed settings (remote): not fetched \\u2014 no usable credentials')\n",
                           encoding="utf-8")
    fake_claude.chmod(0o700)
    request = {"version": 1, "task_id": TASK, "run_nonce": NONCE, "mode": "read-only", "agent": "claude",
               "model": "claude-opus-5-5", "effort": "high", "provider": None, "claude_account": "a",
               "codex_account": None, "recipient": None, "options": {"placement_github_networks": "192.0.2.0/24"},
               "hard_timeout": 600, "silence_timeout": 300, "initial_response_timeout": 300}
    inputs = {"spec": json.dumps(request).encode(), "prompt": b"Review this public checkout."}
    real_popen = subprocess.Popen

    def popen(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if "--placement-launch" in argv:
            raise _Spawned(argv)
        return real_popen(argv, *args, **kwargs)

    for origin in ("https://github.com/agentic-machinery/machinery.git",
                   "https://github.com/learn-ukrainian/learn-ukrainian.github.io.git"):
        with monkeypatch.context() as unit:
            unit.setenv(PRODUCT_ROOT_ENV, "")
            for name in HOST_BINDING_ENV_VARS:
                unit.delenv(name, raising=False)
            unit.setenv(host_context.CONTEXT_ENV, str(binding.file))
            unit.setenv("LU_PYTHON", str(binding.python))
            unit.setenv("HOME", str(home))
            unit.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
            # The exec unit's process state, written by Host.exec and run_placed_provider: restored after each pass.
            for name in (write_boundary.PLACEMENT_HOST_CONTEXT_ENV, ownership.TASK_ID_ENV, "LU_RUNTIME_TMP_BASE_ROOT",
                         hs.MONITOR_HOST_ID_ENV):
                unit.setenv(name, "")
            peer = PeerHost(tmp_path / origin.rsplit("/", 1)[1], unit, origin=origin)
            started = peer.launch(1, inputs=inputs)
            assert started["ok"], started
            unit.setenv("INVOCATION_ID", started["invocation_id"])
            unit.setattr(worker.subprocess, "Popen", popen)
            umask = os.umask(0o077)
            os.umask(umask)
            try:
                if "machinery" in origin:
                    with pytest.raises(_Spawned) as spawned:
                        peer.host.exec(H, 1)
                    argv = spawned.value.args[0]
                    assert argv[argv.index("--mcp-config") + 1] == '{"mcpServers":{}}'
                    assert not any("mcp__sources__" in arg for arg in argv)
                else:
                    # The curriculum row declares a Sources server; this clone lacks it.
                    assert peer.host.exec(H, 1) == 2
                    line = "hands_serve: exec_failed: FileNotFoundError reason=ENOENT path=product_clone"
                    assert line in capsys.readouterr().err
                    # Main reads the cause from the seal: the journal is the peer's own (#2325).
                    assert (peer.host.launch_dir(H, 1) / "out" / "stderr").read_text().splitlines()[-1] == line
            finally:
                os.umask(umask)


@pytest.mark.parametrize("bound", [False, True])
def test_placed_claude_write_requires_peer_binding_and_keeps_refusal_reason(
    peer: PeerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accounts, bound: bool,
) -> None:
    """A label admitted on main must not fall back to the peer's default or lose the local refusal."""
    binding = build_host_layout(tmp_path / "host")
    source = Path(binding.data["repos"]["public"]) / SERVER_RELATIVE_PATH
    source.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).parents[1] / "fixtures" / "product_tree" / SERVER_RELATIVE_PATH, source)
    for name in HOST_BINDING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding.file))
    monkeypatch.setenv("LU_PYTHON", str(binding.python))
    if not bound:
        monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", tmp_path)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    for name in (write_boundary.PLACEMENT_HOST_CONTEXT_ENV, ownership.TASK_ID_ENV, "LU_RUNTIME_TMP_BASE_ROOT",
                 hs.MONITOR_HOST_ID_ENV):
        monkeypatch.setenv(name, "")
    request = {"version": 1, "task_id": TASK, "run_nonce": NONCE, "mode": "workspace-write", "agent": "claude",
               "model": "claude-opus-5-5", "effort": "high", "provider": None, "claude_account": "b",
               "codex_account": None, "recipient": None, "options": {"placement_github_networks": "192.0.2.0/24"},
               "hard_timeout": 600, "silence_timeout": 300, "initial_response_timeout": 300}
    started = peer.launch(1, inputs={"spec": json.dumps(request).encode(), "prompt": b"Hello"})
    monkeypatch.setenv("INVOCATION_ID", started["invocation_id"])
    monkeypatch.setenv("LU_FLEET_COMMS_RELAY", "fixture")
    child_env = worker.child_env

    def fixture_env(spec):
        env = child_env(spec)
        shims = Path(worker.__file__).parents[1] / "agent_runtime" / "shims"
        env["PATH"] = os.pathsep.join((str(accounts.binary.parent), str(shims), env["PATH"]))
        env["LU_FAKE_CLAUDE_DUMP"] = str(accounts.dump)
        return env

    monkeypatch.setattr(worker, "child_env", fixture_env)
    umask = os.umask(0o077)
    try:
        status = peer.host.exec(H, 1)
    finally:
        os.umask(umask)
    out = peer.host.launch_dir(H, 1) / "out"
    if bound:
        assert status == 0, (out / "stderr").read_text()
        (call,) = _calls(accounts, "run")
        assert call["owner"] == BOUND_ACCOUNT_UUID
        assert call["live_access_only"]
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in call["env"]
        assert str(environment.WORKER_SITE) in call["env"]["PYTHONPATH"].split(os.pathsep)  # a suite guard adds its own
        argv = call["argv"]
        assert argv[argv.index("--setting-sources") + 1] == "project,local"
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert "CronCreate" in argv[argv.index("--disallowedTools") + 1].split(",")
        return
    assert status == 2 and not accounts.dump.exists()
    assert not (out / "stdout").exists()
    assert (out / "stderr").read_text() == "hands_serve: exec_failed: ValueError code=claude_account_binding_missing\n"



@pytest.mark.parametrize(("options", "refusal"), [
    ({"require_review_verdict": "True", "review_profile": "ukrainian", "risk": "medium"},
     "code=UKRAINIAN_REVIEW_SEAT_REFUSED"),
    ({"data_class": "public-code"}, "check=dispatcher.checks.check_model_admission"),  # its message has no code
])
def test_placed_claude_review_names_the_admission_check_that_refused_it(
    peer: PeerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, str], refusal: str,
) -> None:
    """Defect class: the peer's own admission refuses a run main admitted, and main reads only ``ValueError`` (#3162).

    The peer's catalog override predates the Ukrainian review seat of the model, as on the second server."""
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    override = config / "model_catalog.yaml"
    override.write_text("models:\n  claude-opus-5-6:\n    roles: [orchestration, architecture, agentic_coding,"
                        " standard_review, critical_review, security_review]\n",
                        encoding="utf-8")
    override.chmod(0o600)
    monkeypatch.setenv("LU_CONFIG_DIR", str(config.resolve()))
    binding = build_host_layout(tmp_path / "host")
    for name in HOST_BINDING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding.file))
    monkeypatch.setenv("LU_PYTHON", str(binding.python))
    for name in (write_boundary.PLACEMENT_HOST_CONTEXT_ENV, ownership.TASK_ID_ENV, "LU_RUNTIME_TMP_BASE_ROOT",
                 hs.MONITOR_HOST_ID_ENV):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(hs, "sources_available", lambda: True)
    monkeypatch.setattr(worker, "_placed_sources_product", lambda: None)
    request = {"version": 1, "task_id": TASK, "run_nonce": NONCE, "mode": "read-only", "agent": "claude",
               "model": "claude-opus-5-6", "effort": "high", "provider": None, "claude_account": "a",
               "codex_account": None, "recipient": None,
               "options": {"placement_github_networks": "192.0.2.0/24", **options},
               "hard_timeout": 600, "silence_timeout": 300, "initial_response_timeout": 300}
    started = peer.launch(1, inputs={"spec": json.dumps(request).encode(), "prompt": b"Review this."})
    monkeypatch.setenv("INVOCATION_ID", started["invocation_id"])
    umask = os.umask(0o077)
    try:
        assert peer.host.exec(H, 1) == 2
    finally:
        os.umask(umask)
    stderr = (peer.host.launch_dir(H, 1) / "out" / "stderr").read_text()
    assert stderr == f"hands_serve: exec_failed: ValueError {refusal}\n"


def test_prepare_fetches_only_missing_commits(peer: PeerHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prepare refused pins absent from the peer before giving the registered origin a chance to supply them."""
    origin = peer.root / "origin"
    subprocess.run(["git", "clone", "--quiet", "--no-local", str(peer.primary), str(origin)], check=True, timeout=60)
    git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    commits = []
    for label in ("pinned base", "pinned head", "unrelated tip"):
        subprocess.run([*git, "commit", "--quiet", "--allow-empty", "-m", label], check=True, timeout=60)
        commits.append(subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=60).strip())
    base, head, unrelated = commits

    requested = []
    real_popen = subprocess.Popen

    def local_transport(args: list[str], *positional: Any, **kwargs: Any) -> subprocess.Popen:
        if kwargs.get("start_new_session") and args[0] == "git":
            separator = args.index("--")
            assert args[separator + 1] == ORIGIN
            assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https"
            requested.append(args[separator + 2:])
            # Keep the real Git negotiation and object store, with a scratch-owned origin in place of HTTPS.
            args = [*args[:separator + 1], origin.as_uri(), *args[separator + 2:]]
            kwargs["env"] = {**kwargs["env"], "GIT_ALLOW_PROTOCOL": "file"}
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", local_transport)
    spec = {"branch": "review/fetch", "origin_url": ORIGIN, "head": head, "base": base}
    reply, _ = peer.call("prepare", h=H, task_id=TASK, nonce=NONCE, spec=spec)
    assert reply["ok"], reply
    pl.check_prepare(reply["report"], spec)
    assert json.loads((peer.host.run_dir(H) / "prepare-fetch.json").read_bytes()) == {
        "commits": [head, base], "result": "fetched",
    }
    assert subprocess.run(["git", "-C", str(peer.primary), "cat-file", "-e", unrelated], check=False,
                          capture_output=True, timeout=60).returncode != 0
    assert not (peer.primary / ".git" / "FETCH_HEAD").exists()

    missing, nonce = "1" * 40, "2" * 32
    h = pl.run_hash(TASK, nonce)
    reply, _ = peer.call("prepare", h=h, task_id=TASK, nonce=nonce, spec={**spec, "head": missing})
    assert reply == {"ok": False, "code": "commit_missing"}
    assert json.loads((peer.host.run_dir(h) / "prepare-fetch.json").read_bytes()) == {
        "commits": [missing], "result": "commit_missing",
    }
    assert requested == [[head, base], [missing]]


def test_fetch_offers_only_distinct_local_commits(peer: PeerHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale HEAD alone makes Git resend history the peer already has on origin/main."""
    git = ["git", "-C", str(peer.primary), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    main = subprocess.check_output([*git, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "main"],
                                   text=True, timeout=60).strip()
    tracking = "refs/remotes/origin/main"
    real_popen = subprocess.Popen
    offers = []

    def offline(args: list[str], *positional: Any, **kwargs: Any) -> subprocess.Popen:
        if kwargs.get("start_new_session") and args[0] == "git":
            offers.append([arg for arg in args if arg.startswith("--negotiation-tip=")])
            args = ["false"]
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", offline)
    for ref, expected in ((main, [peer.head, main]), (peer.head, [peer.head]), ("HEAD^{tree}", [peer.head])):
        subprocess.run([*git, "update-ref", tracking, ref], check=True, timeout=60)
        assert hs._fetch_commits(peer.primary, ORIGIN, ["1" * 40], 30) == "commit_fetch_failed"
        assert offers == [[f"--negotiation-tip={commit}" for commit in expected]]
        offers.clear()


@pytest.mark.parametrize(("private", "helper"), [(True, True), (True, False), (False, True)])
def test_only_a_private_repository_is_fetched_with_the_peers_login(
    peer: PeerHost, monkeypatch: pytest.MonkeyPatch, private: bool, helper: bool,
) -> None:
    """Defect class (#3162): the peer cannot fetch a private repository's commits, or a public fetch carries a login."""
    origin = "https://github.com/sample-org/some-repo.git"
    monkeypatch.setattr(worker.agy_sandbox, "private_repository", lambda slug: private and slug == "sample-org/some-repo")
    monkeypatch.setattr(git_credentials, "verification_credentials", lambda remote: (
        [f"credential.{remote}.helper=!gh"] if helper else []))
    monkeypatch.setenv("GH_CONFIG_DIR", "/peer/gh")
    real_popen, seen = subprocess.Popen, []

    def refused(args: list[str], *positional: Any, **kwargs: Any) -> subprocess.Popen:
        if kwargs.get("start_new_session") and args[0] == "git":
            seen.append((f"credential.{origin}.helper=!gh" in args[:args.index("fetch")], kwargs["env"].get("GH_CONFIG_DIR")))
            args = ["false"]
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", refused)
    assert hs._fetch_commits(peer.primary, origin, ["1" * 40], 30) == "commit_fetch_failed"
    assert seen == [(True, "/peer/gh") if private and helper else (False, None)]


def test_unit_names_are_deterministic_and_stop_and_check_use_them(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: non-deterministic unit name (a unit main cannot address by name after a restart).

    Two independent peers start the same run's launch under one name, ``placement.unit_name(h, n)``; check and
    stop address it by that name only, with no process ID anywhere; a launch whose digest the gate cannot
    recompute is refused before its main process starts.
    """
    names = []
    for label in ("one", "two"):
        peer = PeerHost(tmp_path / label, monkeypatch)
        started = peer.launch(1, inputs={"spec": b"{}"})
        assert started["ok"] and len(started["invocation_id"]) == 32, started
        runs = [call for call in peer.calls() if call[0] == "systemd-run"]
        assert len(runs) == 1
        names.append(next(arg for arg in runs[0] if arg.startswith("--unit=")))
        launch = peer.call("check", h=H)[0]["launches"]["1"]
        assert launch == {"loaded": True, "cgroup_present": True, "gate": "passed", "seal_present": False}
        assert peer.call("stop", h=H, linger=False)[0] == {"ok": True}
        checked = peer.call("check", h=H)[0]
        assert checked["fence"] is True
        assert checked["launches"]["1"] == {"loaded": False, "cgroup_present": False, "gate": "passed",
                                            "seal_present": True}
        unit = pl.unit_name(H, 1)
        systemctl = [call for call in peer.calls() if call[0] == "systemctl"]
        assert ["systemctl", "--user", "stop", unit] in systemctl
        assert all(call[-1] == unit for call in systemctl), systemctl
        assert not any("pid" in arg.lower() or arg == "kill" for call in peer.calls() for arg in call)
        wrong = peer.call("start", h=H, n=2, launch_digest="0" * 64)[0]
        assert wrong == {"ok": False, "code": "fenced"}
    assert names == [f"--unit={pl.unit_name(H, 1)}"] * 2 == [f"--unit=lu-hand-r{H}-1"] * 2

    # A digest the gate cannot recompute (another server's) is refused before any main process starts.
    other = PeerHost(tmp_path / "three", monkeypatch)
    other.call("prepare", h=H, task_id=TASK, nonce=NONCE,
               spec={"branch": "review/x", "origin_url": ORIGIN, "head": other.head, "base": other.head})
    refused = other.call("start", h=H, n=1, launch_digest=pl.launch_digest(TASK, NONCE, "server3", 1,
                                                                            hs.inputs_digest({})))[0]
    assert refused == {"ok": False, "code": "gate_refused"}
    assert other.call("check", h=H)[0]["launches"]["1"]["gate"] == "refused"


def test_no_seal_before_the_main_process_exits(peer: PeerHost) -> None:
    """Defect class: seal before main process exit (main would import files the provider is still writing).

    The seal is registered only as ``ExecStopPost``; run while the main process lives (systemd's variables do
    not prove its exit), it writes nothing, and ``get`` refuses the launch until the unit is quiet.
    """
    assert peer.launch(1, inputs={"spec": b"{}"})["ok"]
    run = next(call for call in peer.calls() if call[0] == "systemd-run")
    props = {arg.split("=", 2)[1]: arg.split("=", 2)[2] for arg in run if arg.startswith("--property=Exec")}
    assert set(props) == {"ExecStartPre", "ExecStopPost"} and props["ExecStopPost"].endswith(f" seal {H} 1")
    invocation = peer.call("check", h=H)[0]
    assert invocation["launches"]["1"]["seal_present"] is False
    gate = json.loads((peer.host.launch_dir(H, 1) / "gate.json").read_text())
    out = peer.host.launch_dir(H, 1) / "out"
    (out / "stdout").write_bytes(b"partial")

    # ExecStop-style variables while the main process runs: no EXIT_CODE, so nothing proves the exit.
    assert peer.seal_step(1, {"INVOCATION_ID": gate["invocation_id"], "SERVICE_RESULT": "success"}) == 1
    assert peer.seal_step(1, {"INVOCATION_ID": gate["invocation_id"]}) == 1
    assert peer.seal_step(1, {"INVOCATION_ID": gate["invocation_id"], "SERVICE_RESULT": "success",
                              "EXIT_CODE": "exited", "EXIT_STATUS": "0", "MAINPID": "4242"}) == 1
    assert not (peer.host.launch_dir(H, 1) / "seal").exists()
    assert peer.call("get", h=H, n=1, name="seal", offset=0, limit=1024)[0] == {"ok": False, "code": "not_collected"}

    (out / "stdout").write_bytes(b"done\n")
    peer.main_exits(1, 0)
    assert peer.call("check", h=H)[0]["launches"]["1"] == {"loaded": False, "cgroup_present": False,
                                                          "gate": "passed", "seal_present": True}
    header, data = peer.call("get", h=H, n=1, name="seal", offset=0, limit=1 << 20)
    seal = json.loads(data)
    assert header == {"ok": True, "len": len(data)}
    assert seal["invocation_id"] == gate["invocation_id"] and seal["exit_status"] == 0
    assert seal["files"] == {"stdout": {"size": 5, "sha256": hashlib.sha256(b"done\n").hexdigest()}}
    assert peer.call("get", h=H, n=1, name="stdout", offset=1, limit=2)[1] == b"on"


def test_release_refused_while_the_cgroup_exists(peer: PeerHost) -> None:
    """Defect class: release while the cgroup exists (a leftover process would outlive its run's records).

    The unit is collected but a process holds its cgroup: check is not quiet and release is refused with every
    record intact; once the cgroup is gone, release tombstones the run and nothing can start in it again.
    """
    assert peer.launch(1, inputs={})["ok"]
    (peer.systemd / "hold-cgroup").touch()
    assert peer.call("stop", h=H, linger=False)[0] == {"ok": True}
    launch = peer.call("check", h=H)[0]["launches"]["1"]
    assert launch["loaded"] is False and launch["cgroup_present"] is True
    assert peer.call("release", h=H)[0] == {"ok": False, "code": "not_collected"}
    listed = peer.call("list")[0]["runs"]
    assert listed[H] == {"task_id": TASK, "nonce": NONCE, "units": [1], "run_dir": True, "fence": True}

    gate = json.loads((peer.host.launch_dir(H, 1) / "gate.json").read_text())
    (peer.cgroups / gate["cgroup"].lstrip("/")).rmdir()
    assert peer.call("release", h=H)[0] == {"ok": True}
    assert peer.call("list")[0] == {"ok": True, "runs": {}}
    assert peer.call("check", h=H)[0] == {"ok": True, "fence": True, "launches": {}}
    assert peer.call("start", h=H, n=2, launch_digest="0" * 64)[0] == {"ok": False, "code": "released"}
    worktrees = subprocess.run(["git", "-C", str(peer.primary), "worktree", "list", "--porcelain"], check=True,
                               capture_output=True, text=True, timeout=60).stdout
    # The checkout is gone; git lists it as prunable until the next prepare prunes it.
    assert worktrees.count("worktree ") - worktrees.count("\nprunable ") == 1


def test_a_stopped_run_still_serves_its_artifacts_and_a_retained_run_stays_on_disk(peer: PeerHost) -> None:
    """Defect class (#3362): the files of a run that was stopped are out of reach, or a repeated request deletes the
    ones main could not copy. Main repeats ``retain`` when its reply is lost; only a plain release deletes them."""
    assert peer.launch(1, inputs={})["ok"]
    launch = peer.host.launch_dir(H, 1)
    source = launch / "out" / ".task" / f"{TASK}.artifacts"
    source.mkdir(parents=True)
    (source / "handoff.md").write_bytes(b"resume here")
    ask = {"h": H, "n": 1, "offset": 0, "limit": 1 << 20}
    assert peer.call("get", name=pl.ARTIFACT_MANIFEST, **ask)[0] == {"ok": False, "code": "not_collected"}
    assert peer.call("stop", h=H, linger=False)[0] == {"ok": True}
    (launch / "seal").unlink(missing_ok=True)  # a seal step that systemd killed
    [row] = json.loads(peer.call("get", name=pl.ARTIFACT_MANIFEST, **ask)[1])
    assert row == {"path": "handoff.md", "size": 11, "sha256": hashlib.sha256(b"resume here").hexdigest()}
    assert peer.call("get", name="artifact-0", **ask)[1] == b"resume here"
    assert peer.call("get", name="artifact-1", **ask)[0] == {"ok": False, "code": "not_listed"}

    for _ in range(2):
        assert peer.call("retain", h=H)[0] == {"ok": True}
        assert peer.call("list")[0] == {"ok": True, "runs": {}}
    kept = peer.host.root / "trash" / H
    assert (kept / source.relative_to(peer.host.run_dir(H)) / "handoff.md").read_bytes() == b"resume here"
    assert peer.call("release", h=H)[0] == {"ok": True} and not kept.exists()


@pytest.mark.parametrize("rule", ["symlink", "hardlink", "special_file", "unsafe_name", "unreadable_file",
                                  "unreadable_directory", "depth"])
def test_bad_entry_cannot_hide_a_safe_sibling_or_leak_its_name(tmp_path, monkeypatch, rule):
    """#3362: the peer threw away a complete handoff because one other entry could not travel."""
    host = _bare_host(tmp_path / "peer", monkeypatch)
    host.prepare(H, TASK, NONCE, _BARE_SPEC)
    root = host.launch_dir(H, 1) / "out" / ".task" / f"{TASK}.artifacts"
    root.mkdir(parents=True)
    (root / "good").write_bytes(b"safe")
    outside = tmp_path / "outside"
    outside.write_bytes(b"private")
    bad = root / "private-name"
    if rule == "symlink":
        bad.symlink_to(tmp_path, target_is_directory=True)
    elif rule == "hardlink":
        bad.hardlink_to(outside)
    elif rule == "special_file":
        os.mkfifo(bad)
    elif rule == "unreadable_file":
        bad.touch(mode=0o200)
    elif rule == "unreadable_directory":
        bad.mkdir(mode=0o300)
    elif rule == "depth":
        bad = root.joinpath(*(["dir"] * 32), bad.name)
        bad.parent.mkdir(parents=True)
        bad.touch()
    else:
        bad = root / "private-name\n"
        bad.touch()
    try:
        raw = host.get(H, 1, pl.ARTIFACT_MANIFEST, 0, 1 << 20)[1]
        assert b"private" not in raw
        manifest = json.loads(raw)
        assert manifest["omitted"] == {rule: [hashlib.sha256(os.fsencode(bad.relative_to(root))).hexdigest()]}
        assert [row["path"] for row in manifest["files"]] == ["good"]
        assert host.get(H, 1, "artifact-0", 0, 10)[1] == b"safe"
        with pytest.raises(hs.Refusal, match="not_listed"):
            host.get(H, 1, "artifact-1", 0, 10)
    finally:
        if rule == "unreadable_directory":
            bad.chmod(0o700)


@pytest.mark.parametrize("rule", ["file_count", "directory_count", "byte_budget", "unreadable_directory",
                                  "symlink", "parent_symlink", "output_symlink", "changed", "omission_count"])
def test_artifact_refusals_do_not_lose_the_rule_or_expose_paths(tmp_path, monkeypatch, rule):
    """#3362: a refused export was indistinguishable from every other failure, or even from an empty tree."""
    host = _bare_host(tmp_path / "peer", monkeypatch)
    host.prepare(H, TASK, NONCE, _BARE_SPEC)
    launch = host.launch_dir(H, 1)
    root = launch / "out" / ".task" / f"{TASK}.artifacts"
    root.parent.mkdir(parents=True)
    if rule == "output_symlink":
        root.parent.rmdir()
        root.parent.parent.rmdir()
        root.parent.parent.symlink_to(tmp_path)
        (tmp_path / ".task").mkdir()
    if rule == "parent_symlink":
        root.parent.rmdir()
        root.parent.symlink_to(tmp_path)
    if rule == "symlink":
        root.symlink_to(tmp_path)
    else:
        root.mkdir()
    leaf = root / "private-name"
    limits = {"file_count": 2048, "directory_count": 1024, "omission_count": 3072}
    if rule in limits:
        def add_entry(i):
            if rule == "directory_count":
                (root / str(i)).mkdir()
            else:
                (root / (f"bad:{i}" if rule == "omission_count" else str(i))).touch()

        for i in range(limits[rule]):
            add_entry(i)
        # The old input limits refused even a tree at the supported artifact boundary.
        pl._staged_files(root, 0, artifacts=True, omitted={})
        add_entry(limits[rule])
    elif rule == "byte_budget":
        with leaf.open("wb") as stream:
            stream.truncate(512 * 1024 * 1024 + 1)
    elif rule == "unreadable_directory":
        root.chmod(0o300)
    elif rule in {"changed", "parent_symlink", "output_symlink"}:
        leaf.write_bytes(b"private")
        if rule == "changed":
            original = pl.safe_open_below

            def swap(fd, name, flags):
                leaf.rename(root / "old")
                leaf.write_bytes(b"new")
                return original(fd, name, flags)

            monkeypatch.setattr(pl, "safe_open_below", swap)
    try:
        with pytest.raises(hs.Refusal) as refused:
            host.get(H, 1, pl.ARTIFACT_MANIFEST, 0, 1 << 20)
        assert refused.value.code == f"placement_artifacts_invalid_{rule}"
        assert not (launch / "artifacts").exists()
    finally:
        if rule == "unreadable_directory":
            root.chmod(0o700)


def test_missing_identity_cannot_turn_a_retained_handoff_into_no_file(tmp_path, monkeypatch):
    """#3362: missing run metadata must not select a nonexistent artifact directory and allow release."""
    host = _bare_host(tmp_path / "peer", monkeypatch)
    host.prepare(H, TASK, NONCE, _BARE_SPEC)
    root = host.launch_dir(H, 1) / "out" / ".task" / f"{TASK}.artifacts"
    root.mkdir(parents=True)
    (root / "proof").touch()
    (host.run_dir(H) / "run.json").unlink()
    with pytest.raises(hs.Refusal, match="identity_mismatch"):
        host.get(H, 1, pl.ARTIFACT_MANIFEST, 0, 1 << 20)


def test_a_power_loss_never_turns_artifact_files_into_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#3362): the peer lost blobs it had not synced and answers ``not_listed``, so main records that
    there was no file and releases the run directory that still holds the worker's own copy."""
    host = _bare_host(tmp_path / "peer", monkeypatch)
    host.prepare(H, TASK, NONCE, _BARE_SPEC)
    disk = Disk()
    monkeypatch.setattr(os, "fsync", disk.fsync)
    launch = host.launch_dir(H, 1)
    source = launch / "out" / ".task" / f"{TASK}.artifacts"
    source.mkdir(parents=True)
    (source / "handoff.md").write_bytes(b"resume here")
    manifest = host.get(H, 1, pl.ARTIFACT_MANIFEST, 0, 1 << 20)[1]
    exported = launch / "artifacts"
    assert disk.durable_size(launch, exported / pl.ARTIFACT_MANIFEST) == len(manifest)
    assert disk.durable_size(launch, exported / "artifact-0") == len(b"resume here")

    (launch / "seal").write_text(json.dumps({"files": {pl.ARTIFACT_MANIFEST: {}}}))  # sealed, and its blob is gone
    with pytest.raises(hs.Refusal, match="sealed_file_missing"):
        host.get(H, 1, pl.ARTIFACT_MANIFEST, 0, 1 << 20)


class Killed(BaseException):
    """The serving process died here: no handler of the code under test runs."""


class Disk:
    """What survives a power loss, as fsync reports it on Linux: a file's bytes up to its last clean fsync and a
    directory's names as of its last clean fsync. A failed fsync of a file poisons it: later fsyncs report clean
    but never write the bytes that failed (the kernel dropped the error and marked the pages clean).

    ``fail_at`` names the armed fsync call (1-based) that fails: with EIO, or with ``crash`` the process is killed
    just before it (``Killed``) and nothing is poisoned. ``fsync`` itself writes nothing.
    """

    def __init__(self, fail_at: int | None = None, *, crash: bool = False) -> None:
        self.fail_at, self.crash, self.armed, self.calls = fail_at, crash, False, 0
        self.file_calls: list[int] = []
        self.size: dict[int, int] = {}
        self.poisoned: set[int] = set()
        self.names: dict[int, dict[str, int]] = {}
        self._unlink = os.unlink

    def fsync(self, fd: int) -> None:
        info = os.fstat(fd)
        if self.armed:
            self.calls += 1
            if stat.S_ISREG(info.st_mode):
                self.file_calls.append(self.calls)
            if self.calls == self.fail_at:
                if self.crash:
                    raise Killed
                if stat.S_ISREG(info.st_mode):
                    self.poisoned.add(info.st_ino)
                raise OSError(errno.EIO, "injected fsync failure")
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(os.dup(fd)) as entries:
                self.names[info.st_ino] = {entry.name: entry.inode() for entry in entries}
        elif info.st_ino not in self.poisoned:
            self.size[info.st_ino] = info.st_size

    def unlink(self, path: Any, *, dir_fd: int | None = None) -> None:
        info = os.lstat(path, dir_fd=dir_fd)
        if info.st_nlink == 1:  # the inode goes; its number may be reused
            self.size.pop(info.st_ino, None)
            self.poisoned.discard(info.st_ino)
        self._unlink(path, dir_fd=dir_fd)

    def durable_size(self, root: Path, path: Path) -> int | None:
        """The bytes of ``path`` a power loss keeps, or None when it or some name from ``root`` down to it is not."""
        if not path.exists():
            return None
        cursor = root
        for part in path.relative_to(root).parts:
            if self.names.get(os.stat(cursor).st_ino, {}).get(part) != os.stat(cursor / part).st_ino:
                return None
            cursor = cursor / part
        return self.size.get(os.stat(path).st_ino, 0 if path.is_dir() else None)


def _bare_host(root: Path, monkeypatch: pytest.MonkeyPatch) -> hs.Host:
    """A host on its own state root whose git and filesystem sync are fakes that succeed (git's checkout is outside
    these oracles) and whose units are all quiet."""
    root.mkdir(mode=0o700, parents=True)

    def git(_path: Path, *args: str, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args, 0, b"commit\n" if args[0] == "cat-file" else b"", b"")

    monkeypatch.setattr(hs, "_git", git)
    monkeypatch.setattr(hs, "_sync_filesystem", lambda *_args: None)
    monkeypatch.setattr(hs.Host, "unit_active", lambda _self, _unit: False)  # no systemd: every unit is quiet
    return hs.Host(hs.ServeSettings(SERVER, root, WHEEL, {ORIGIN: root / "primary"}, cgroup_root=root / "cgroup"),
                   root / "settings.json")


_BARE_SPEC = {"branch": "review/x", "origin_url": ORIGIN, "head": "0" * 40, "base": "0" * 40}


def _run_with_fault(root: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int | None, *,
                    crash: bool = False) -> tuple[str, Disk]:
    """Prepare, upload one three-chunk blob as ``placement.upload`` does, then release; a call that fails has no
    reply, so it is sent again as main does. Every answer must be for state already on disk. The upload's outcome
    is ``done`` or the client's refusal of an answer below its offset."""
    host = _bare_host(root, monkeypatch)
    disk = Disk(fail_at, crash=crash)
    monkeypatch.setattr(os, "fsync", disk.fsync)
    monkeypatch.setattr(os, "unlink", disk.unlink)
    run = host.run_dir(H)
    lost = [0]

    def answered(call: Any, *args: Any) -> Any:
        while True:
            try:
                return call(*args)
            except (OSError, Killed):
                lost[0] += 1
                assert lost[0] <= 3

    disk.armed = True
    answered(host.prepare, H, TASK, NONCE, _BARE_SPEC)
    assert disk.durable_size(root, run / "run.json") is not None, fail_at
    data, inputs = b"0123456789abcd", run / "inputs"
    digest, offset, outcome = hashlib.sha256(data).hexdigest(), 0, ""
    while not outcome:
        committed = answered(host.put, H, "spec", digest, len(data), offset, data[offset:offset + 5])["committed"]
        if committed:
            assert disk.durable_size(root, inputs / "meta" / "spec.json") is not None, (fail_at, committed)
        if committed == len(data):
            assert disk.durable_size(root, inputs / "data" / "spec") == len(data), (fail_at, committed)
            outcome = "done"
            continue
        assert committed == 0 or (disk.durable_size(root, inputs / "partial" / "spec") or -1) >= committed, (
            fail_at, committed)
        if committed < offset:
            outcome = "offset_invalid"  # placement.upload refuses it: the upload fails, nothing is acknowledged
        offset = committed
    answered(host.release, H)
    assert disk.durable_size(root, host.tombstone(H)) is not None, fail_at
    for area in (run.parent, root / "trash"):
        assert H not in disk.names.get(os.stat(area).st_ino, {}), (fail_at, area.name)
    return outcome, disk


def test_answers_only_for_synced_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: state acknowledged before it is durable (after a power loss the peer would lack a run, an input
    byte or a release that main counts as done).

    Each fsync of a prepare, an upload and a release fails in turn (EIO, with Linux's later-fsync-reports-clean
    behaviour), and the call dies just before each file sync in turn; the failed call is sent again. Every answer is covered by synced bytes and synced names from the
    state root down: a retry that finds what an interrupted call left (a renamed run, a published blob, an input
    record, a partial file, a moved run) syncs it before answering, and a partial whose sync failed is dropped,
    never credited.
    """
    clean, disk = _run_with_fault(tmp_path / "clean", monkeypatch, None)
    assert clean == "done" and disk.calls > 20
    outcomes = set()
    faults = [(at, False) for at in range(1, disk.calls + 1)] + [(at, True) for at in disk.file_calls]
    for fail_at, crash in faults:
        monkeypatch.undo()
        outcome, faulted = _run_with_fault(tmp_path / f"fault{fail_at}{'c' * crash}", monkeypatch, fail_at,
                                           crash=crash)
        assert faulted.calls >= fail_at, fail_at
        outcomes.add(outcome)
    assert outcomes == {"done", "offset_invalid"}


def _publish_unsynced(path: Path, root: Path, data: bytes | None) -> None:
    """Leave ``path`` as an interrupted call does: its content synced (``data`` for a file, None for a directory)
    but its name not."""
    pl._mkdir_durable(path.parent, root)
    staged = path.with_name(".staged")
    if path.exists():
        os.rename(path, staged)
        pl._fsync_dir(path.parent)  # the durable directory forgets the name
    elif data is None:
        staged.mkdir()
    else:
        staged.write_bytes(data)
        fd = os.open(staged, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
    os.replace(staged, path)  # its directory sync never ran


_SEAL = b'{"files": {}}'
_GATE = b'{"cgroup": "/unit", "gate": "passed", "invocation_id": "0"}'
_RECORDS: dict[str, tuple[Any, bytes | None, dict[str, tuple[Any, object]]]] = {
    "tombstone": (lambda host: host.tombstone(H), b"{}", {
        "check": (lambda host: host.check(H)["fence"], True),
        "stop": (lambda host: host.stop(H, False), {}),
        "put": (lambda host: host.put(H, "spec", "0" * 64, 1, 0, b"x"), "released"),
        "start": (lambda host: host.start(H, 1, "0" * 64), "released"),
        "prepare": (lambda host: host.prepare(H, TASK, NONCE, _BARE_SPEC), "released"),
        "get": (lambda host: host.get(H, 1, "seal", 0, 1), "released"),
    }),
    "fence": (lambda host: host.run_dir(H) / "fence", b"{}", {
        "check": (lambda host: host.check(H)["fence"], True),
        "put": (lambda host: host.put(H, "spec", "0" * 64, 1, 0, b"x"), "fenced"),
        "start": (lambda host: host.start(H, 1, "0" * 64), "fenced"),
        "prepare": (lambda host: host.prepare(H, TASK, NONCE, _BARE_SPEC), "fenced"),
        "list": (lambda host: host.list()["runs"][H]["fence"], True),
    }),
    "seal": (lambda host: host.launch_dir(H, 1) / "seal", _SEAL, {
        "check": (lambda host: host.check(H)["launches"]["1"]["seal_present"], True),
        "get": (lambda host: host.get(H, 1, "seal", 0, 1 << 20)[1], _SEAL),
    }),
    "gate": (lambda host: host.launch_dir(H, 1) / "gate.json", _GATE, {
        "check": (lambda host: host.check(H)["launches"]["1"]["gate"], "passed"),
    }),
    "launch": (lambda host: host.launch_dir(H, 1), None, {
        "check": (lambda host: sorted(host.check(H)["launches"]), ["1"]),
        "list": (lambda host: host.list()["runs"][H]["units"], [1]),
        "start": (lambda host: host.start(H, 1, "0" * 64), "launch_exists"),
    }),
    "run": (lambda host: host.run_dir(H), None, {
        "list": (lambda host: sorted(host.list()["runs"]), [H]),
    }),
}


@pytest.mark.parametrize("record", sorted(_RECORDS))
def test_answers_only_for_synced_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str) -> None:
    """Defect class: answer derived from an unsynced name (after a power loss the peer would lack a tombstone,
    fence, seal, gate record, launch or run that main was told about).

    An interrupted call can leave a record whose content is synced but whose name is not. Every verb that answers
    from that name (a fence, a refusal, a seal, a gate result, a launch or run listed) first syncs its directory.
    """
    locate, data, verbs = _RECORDS[record]
    for verb, (call, expected) in verbs.items():
        monkeypatch.undo()
        host = _bare_host(tmp_path / f"{record}-{verb}", monkeypatch)
        disk = Disk()
        monkeypatch.setattr(os, "fsync", disk.fsync)
        host.prepare(H, TASK, NONCE, _BARE_SPEC)
        if record in ("seal", "gate"):
            pl._mkdir_durable(host.launch_dir(H, 1), host.root)
        path = locate(host)
        _publish_unsynced(path, host.root, data)
        assert disk.durable_size(host.root, path) is None
        try:
            answer = call(host)
        except hs.Refusal as refusal:
            answer = refusal.code
        assert answer == expected, (verb, answer)
        assert disk.durable_size(host.root, path) == (0 if data is None else len(data)), verb


def test_prepare_reports_a_checkout_only_after_syncing_it(peer: PeerHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: checkout reported before it is durable (git writes a checkout, its registration and its branch
    without syncing them, and main records the run prepared on the report).

    Both the first prepare and a retry that finds the checkout sync the filesystems of the checkout and the
    primary before the report; a failed sync is the typed refusal ``sync_failed``.
    """
    events: list[str] = []
    synced = hs._sync_filesystem
    report = hs._checkout_report

    def sync(path: Path, timeout: float) -> None:
        synced(path, timeout)
        events.append(f"sync {path.name}")

    def reported(*args: Any) -> dict[str, Any]:
        events.append("report")
        return report(*args)

    monkeypatch.setattr(hs, "_sync_filesystem", sync)
    monkeypatch.setattr(hs, "_checkout_report", reported)
    spec = {"branch": "review/x", "origin_url": ORIGIN, "head": peer.head, "base": peer.head}
    for _attempt in range(2):
        events.clear()
        prepared = peer.call("prepare", h=H, task_id=TASK, nonce=NONCE, spec=spec)[0]
        assert prepared["ok"], prepared
        assert events == ["sync checkout", "sync primary", "report"], events

    def refused(path: Path, timeout: float) -> None:
        raise hs.Refusal("sync_failed")

    monkeypatch.setattr(hs, "_sync_filesystem", refused)
    assert peer.call("prepare", h=H, task_id=TASK, nonce=NONCE, spec=spec)[0] == {"ok": False, "code": "sync_failed"}
    with pytest.raises(hs.Refusal, match="sync_failed"):
        synced(peer.root / "missing", 30.0)


def test_release_answers_for_its_own_run_whatever_other_leftovers_do(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: release held by an unrelated leftover (a stuck cleanup of another run would keep this run
    listed with its branch held, and the next prepare of its task would be refused ``worktree_refused``).

    Trash holds another repository's run whose ``git worktree prune`` never returns, and an entry that cannot be
    deleted. Releasing this run answers at once and leaves both alone, and a new run of the same task on the same
    branch prepares. The other run's own release, which main repeats until it is answered, deletes its leftover.
    """
    peer = PeerHost(tmp_path / "peer", monkeypatch)
    stuck, origin2 = tmp_path / "stuck", "https://example.invalid/org/other.git"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(stuck)]
    stuck.mkdir()
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True, timeout=60)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True, timeout=60)
    stuck_head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                                timeout=60).stdout.strip()
    marker, fake_bin = tmp_path / "prune-hangs", tmp_path / "fake-git"
    fake_bin.mkdir()
    (fake_bin / "git").write_text(textwrap.dedent(f"""\
        #!{sys.executable} -I
        import os, signal, sys
        args = sys.argv[1:]
        if os.path.exists({str(marker)!r}) and args[:4] == ["-C", {str(stuck)!r}, "worktree", "prune"]:
            signal.pause()
        os.execv({shutil.which("git")!r}, [{shutil.which("git")!r}, *args])
        """), encoding="utf-8")
    (fake_bin / "git").chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    peer.host = hs.Host(dataclasses.replace(peer.host.settings, git_timeout_s=2.0,
                                            repositories={ORIGIN: peer.primary, origin2: stuck}), peer.settings_path)
    # The 2 s timeout is for the hung prune. syncfs keeps running for real, with a timeout a loaded runner meets.
    synced = hs._sync_filesystem
    monkeypatch.setattr(hs, "_sync_filesystem", lambda path, _timeout: synced(path, 60.0))

    # Another run's release was interrupted after its move: its checkout of the stuck repository sits in trash.
    other_nonce = "f" * 32
    other = pl.run_hash(TASK, other_nonce)
    assert peer.call("prepare", h=other, task_id=TASK, nonce=other_nonce,
                     spec={"branch": "review/y", "origin_url": origin2, "head": stuck_head, "base": stuck_head})[0]["ok"]
    pl._write_json(peer.host.tombstone(other), {"released": True}, root=peer.host.root)
    (peer.host.root / "trash").mkdir()
    os.rename(peer.host.run_dir(other), peer.host.root / "trash" / other)
    undeletable = peer.host.root / "trash" / ("e" * 24) / "locked"
    undeletable.mkdir(parents=True)
    (undeletable / "file").write_bytes(b"x")
    undeletable.chmod(0o500)
    marker.touch()

    spec = {"branch": "review/x", "origin_url": ORIGIN, "head": peer.head, "base": peer.head}
    try:
        assert peer.launch(1, inputs={"spec": b"{}"})["ok"]
        peer.main_exits(1, 0)
        assert peer.call("release", h=H)[0] == {"ok": True}
        assert peer.call("list")[0] == {"ok": True, "runs": {}}
        again_nonce = "1" * 32
        again = peer.call("prepare", h=pl.run_hash(TASK, again_nonce), task_id=TASK, nonce=again_nonce, spec=spec)[0]
        assert again["ok"], again
        pl.check_prepare(again["report"], spec)
        assert (peer.host.root / "trash" / other).is_dir() and undeletable.is_dir()
        assert peer.call("release", h=other)[0] == {"ok": True}
        assert not (peer.host.root / "trash" / other).exists() and undeletable.is_dir()
    finally:
        undeletable.chmod(0o700)


@pytest.mark.parametrize("response", [200, 204, 301, 307, 503, TimeoutError(), ConnectionRefusedError(),
                                      http.client.BadStatusLine("invalid")])
def test_hello_sources_never_follows_a_redirect_or_proxy_or_accepts_a_failed_probe(peer, monkeypatch, response):
    calls = []

    class Connection:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == (LOOPBACK, 8766)
            assert 0 < timeout <= 2

        def connect(self):
            self.sock = self

        def recv(self, size, flags):
            assert (size, flags) == (1, socket.MSG_PEEK)
            return b"H"

        def request(self, method, path, **kwargs):
            calls.append((method, path))

        def getresponse(self):
            if isinstance(response, Exception):
                raise response
            return self

        status = response

        def close(self):
            pass

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid")
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(peer.host, "_memory_current", lambda _: 0)
    assert peer.host.hello()["sources_available"] is (response == 200)
    assert calls == [("GET", "/health")]


@pytest.mark.parametrize("value", [True, False, 1, 0, "true", None, [], {}])
def test_ssh_hello_requires_a_real_boolean_but_accepts_legacy_omission(monkeypatch, value):
    hands = SshHands.__new__(SshHands)
    hands.server = SERVER
    reply = dict(ok=True, server=SERVER, protocol_version=1, wheel_sha256=WHEEL, available_cpu=2,
                 boot_id="12345678-1234-1234-1234-123456789abc", available_memory_bytes=128,
                 ops_slice_memory_bytes=0, runner_slice_memory_bytes=0)
    monkeypatch.setattr(hands, "_call", lambda verb: (reply, b""))
    assert hands.hello()["sources_available"] is False
    reply["sources_available"] = value
    if type(value) is bool:
        assert hands.hello()["sources_available"] is value
    else:
        with pytest.raises(pl.PlacementError, match="placement_hello_invalid"):
            hands.hello()


@pytest.mark.parametrize("field", ["models", "accounts", "repositories"])
@pytest.mark.parametrize("value", [["one", "two"], [], None, "one", ["one", 2], {"one": 1}, True])
def test_ssh_hello_accepts_only_a_list_of_names_for_what_a_peer_can_run(monkeypatch, field, value):
    """Defect class (#3162): the client drops or refuses the peer's capability report, or trusts a malformed one."""
    hands = SshHands.__new__(SshHands)
    hands.server = SERVER
    reply = dict(ok=True, server=SERVER, protocol_version=1, wheel_sha256=WHEEL, available_cpu=2,
                 boot_id="12345678-1234-1234-1234-123456789abc", available_memory_bytes=128,
                 ops_slice_memory_bytes=0, runner_slice_memory_bytes=0)
    monkeypatch.setattr(hands, "_call", lambda verb: (reply, b""))
    assert hands.hello()[field] is None
    reply[field] = value
    if value in (["one", "two"], [], None):
        assert hands.hello()[field] == value
    else:
        with pytest.raises(pl.PlacementError, match="placement_hello_invalid"):
            hands.hello()


@pytest.mark.parametrize("value", [0, 1.5, None, -0.1, float("nan"), float("inf"), "1", True])
def test_ssh_hello_accepts_only_a_usable_load(monkeypatch, value):
    """Defect class (#2798): a malformed load passes the comparison with the aim, so a busy peer looks idle."""
    hands = SshHands.__new__(SshHands)
    hands.server = SERVER
    reply = dict(ok=True, server=SERVER, protocol_version=1, wheel_sha256=WHEEL, available_cpu=2,
                 boot_id="12345678-1234-1234-1234-123456789abc", available_memory_bytes=128,
                 ops_slice_memory_bytes=0, runner_slice_memory_bytes=0)
    monkeypatch.setattr(hands, "_call", lambda verb: (reply, b""))
    assert hands.hello()["load_per_cpu"] is None
    reply["load_per_cpu"] = value
    if value in (0, 1.5, None) and value is not True:
        assert hands.hello()["load_per_cpu"] == value
    else:
        with pytest.raises(pl.PlacementError, match="placement_hello_invalid"):
            hands.hello()


def test_a_reply_that_names_a_field_twice_is_no_answer(monkeypatch):
    """Defect class (#2798): JSON keeps the last of two equal keys, so a contradictory load report passes as idle."""
    hands = SshHands.__new__(SshHands)
    hands.server, hands.timeout_s, hands.reply_max_bytes, hands.alive_count_max = SERVER, 1.0, 4096, 1
    monkeypatch.setattr(hands, "argv", lambda *_a, **_k: [])
    reply = json.dumps(dict(ok=True, server=SERVER, protocol_version=1, wheel_sha256=WHEEL, available_cpu=2,
                            boot_id="12345678-1234-1234-1234-123456789abc", available_memory_bytes=128,
                            ops_slice_memory_bytes=0, runner_slice_memory_bytes=0, load_per_cpu=0.1))
    for line in (reply, reply.replace('"load_per_cpu"', '"load_per_cpu": 9.0, "load_per_cpu"')):
        monkeypatch.setattr("lu_machinery.dispatcher.hands_ssh._run", lambda *_, line=line: (0, f"{line}\n".encode(), True))
        if line == reply:
            assert hands.hello()["load_per_cpu"] == 0.1
        else:
            with pytest.raises(pl.HandsReplyLost):
                hands.hello()


def test_hello_reads_a_nested_runner_slice_at_its_cgroup_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#2313): a dashed slice name is read as one flat cgroup directory. systemd nests
    ``actions-runners.slice`` under ``actions.slice``, so the flat read finds nothing, ``hello`` reports 0 bytes of
    runner memory and main deducts the whole runner reserve while the runners are busy. A name with an empty
    nesting step (doubled, leading or trailing dash) resolves to no slice and is refused when settings load."""
    cgroups = tmp_path / "cgroup"
    (cgroups / f"user.slice/user-{os.getuid()}.slice").mkdir(parents=True)
    (cgroups / f"user.slice/user-{os.getuid()}.slice/memory.current").write_text("4096\n")
    (cgroups / "actions.slice/actions-runners.slice").mkdir(parents=True)
    (cgroups / "actions.slice/actions-runners.slice/memory.current").write_text("7340032\n")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings = hs.ServeSettings(SERVER, state, WHEEL, cgroup_root=cgroups, runner_slice="actions-runners.slice")
    monkeypatch.setattr(hs, "sources_available", lambda: False)
    hello = hs.Host(settings, tmp_path / "settings.json").hello()
    assert (hello["ops_slice_memory_bytes"], hello["runner_slice_memory_bytes"]) == (4096, 7340032)
    assert hs.slice_cgroup("a-b-c.slice") == "a.slice/a-b.slice/a-b-c.slice"
    for name in ("actions--runners.slice", "actions-.slice"):
        with pytest.raises(ValueError, match="runner_slice must name a slice unit"):
            dataclasses.replace(settings, runner_slice=name)


def test_tombstones_pruned_after_retention(peer: PeerHost, capfd: pytest.CaptureFixture[str]) -> None:
    """Defect class: tombstones never pruned (every released run would leave a file on the peer for ever).

    ``list``, which main sends on every reconcile pass, expires tombstones older than ``tombstone_retention_s``
    with no further release. A recent tombstone stays, and so does an old one whose run directory is still there
    (its release never finished), so that run can never come back unfenced. An expiry that fails never decides
    the answer.
    """
    for short in (peer.host.settings.lock_timeout_s + 1, hs.TOMBSTONE_RETENTION_MIN_S - 1):
        with pytest.raises(ValueError, match="tombstone_retention_s must be at least a day"):
            dataclasses.replace(peer.host.settings, tombstone_retention_s=short)
    assert dataclasses.replace(peer.host.settings, tombstone_retention_s=hs.TOMBSTONE_RETENTION_MIN_S)
    spec = {"branch": "review/x", "origin_url": ORIGIN, "head": peer.head, "base": peer.head}
    runs = {label: (nonce, pl.run_hash(TASK, nonce)) for label, nonce in
            (("old", "a" * 32), ("recent", "b" * 32), ("unfinished", "c" * 32))}
    for label, (nonce, h) in runs.items():
        prepared = peer.call("prepare", h=h, task_id=TASK, nonce=nonce, spec={**spec, "branch": f"review/{label}"})
        assert prepared[0]["ok"], prepared
    for label in ("old", "recent"):
        assert peer.call("release", h=runs[label][1])[0] == {"ok": True}
    pl._write_json(peer.host.tombstone(runs["unfinished"][1]), {"released": True}, root=peer.host.root)
    expired = time.time() - peer.host.settings.tombstone_retention_s - 60
    for label in ("old", "unfinished"):
        os.utime(peer.host.tombstone(runs[label][1]), (expired, expired))

    tombstones = peer.host.root / "tombstones"
    if os.geteuid() != 0:  # root reads it anyway
        tombstones.chmod(0o300)
        try:
            assert set(peer.call("list")[0]["runs"]) == {runs["unfinished"][1]}
        finally:
            tombstones.chmod(0o700)
        assert "tombstone expiry stopped: PermissionError" in capfd.readouterr().err
        assert len(os.listdir(tombstones)) == 3
    assert set(peer.call("list")[0]["runs"]) == {runs["unfinished"][1]}
    assert sorted(os.listdir(tombstones)) == sorted(runs[label][1] for label in ("recent", "unfinished"))
    assert peer.call("check", h=runs["unfinished"][1])[0]["fence"] is True


def test_stray_entries_in_runs_are_skipped_and_warned_without_hiding_real_runs(
    peer: PeerHost, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a stray folder or file in ``runs/`` breaks ``hands_serve`` ``list`` and stops main from
    collecting real runs.

    Non-run names are skipped and named in ``warnings`` while all real runs are still listed and accepted by
    ``SshHands.list()`` / ``placement._inventory()``. A valid-named run folder with missing or unreadable content
    is not treated as a stray and keeps failing as before.
    """
    spec = {"branch": "review/x", "origin_url": ORIGIN, "head": peer.head, "base": peer.head}
    first_nonce, second_nonce = "1" * 32, "2" * 32
    first_h, second_h = pl.run_hash(TASK, first_nonce), pl.run_hash(TASK, second_nonce)
    for label, nonce, h in (("first", first_nonce, first_h), ("second", second_nonce, second_h)):
        prepared = peer.call("prepare", h=h, task_id=TASK, nonce=nonce, spec={**spec, "branch": f"review/{label}"})
        assert prepared[0]["ok"], prepared

    runs_dir = peer.host.root / "runs"
    stray_dir = runs_dir / "stray-folder"
    stray_file = runs_dir / "stray-file.txt"
    stray_dir.mkdir()
    stray_file.write_bytes(b"not a run\n")

    reply = peer.call("list")[0]
    assert reply["ok"] is True
    assert set(reply["runs"]) == {first_h, second_h}
    warnings = reply.get("warnings")
    assert isinstance(warnings, list)
    assert any("stray-folder" in item for item in warnings), warnings
    assert any("stray-file.txt" in item for item in warnings), warnings

    # Main's reader (SshHands.list + placement._inventory) accepts the reply with warnings today.
    def transport(argv: list[str], stdin: bytes, *_rest: Any, **_kw: Any) -> tuple[int, bytes, bool]:
        out = io.BytesIO()
        code = hs.serve(peer.host, argv[-1], io.BytesIO(stdin), out)
        return code, out.getvalue(), True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    hands = SshHands(
        SERVER, address=LOOPBACK, host_key_alias=SERVER, identity_file="/key", known_hosts_file="/known",
        bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8",
    )
    inventory = pl._inventory(hands)
    assert set(inventory) == {first_h, second_h}
    assert (inventory[first_h].task_id, inventory[first_h].nonce) == (TASK, first_nonce)
    assert (inventory[second_h].task_id, inventory[second_h].nonce) == (TASK, second_nonce)

    # A folder with a valid run hash but missing or damaged run.json is not a stray.
    damaged = runs_dir / ("0" * 24)
    damaged.mkdir()
    damaged_reply = peer.call("list")[0]
    assert damaged_reply["ok"] is True and ("0" * 24) in damaged_reply["runs"]
    assert not any(("0" * 24) in item for item in damaged_reply["warnings"])
    with pytest.raises(pl._ReplyInvalid):
        pl._inventory(hands)
    (damaged / "run.json").write_bytes(b"not json")
    assert peer.call("list")[0] == {"ok": False, "code": "record_invalid"}

    shutil.rmtree(damaged)
    stray_dir.rmdir()
    stray_file.unlink()
    clean = peer.call("list")[0]
    assert clean["ok"] is True and set(clean["runs"]) == {first_h, second_h} and "warnings" not in clean


def test_stray_entries_in_tombstones_are_skipped_and_do_not_break_list(peer: PeerHost) -> None:
    """Defect class: a stray file or folder in ``tombstones/`` breaks ``hands_serve`` ``list`` during tombstone
    expiry (``record_invalid``) or aborts expiry before later expired tombstones are pruned."""
    spec = {"branch": "review/x", "origin_url": ORIGIN, "head": peer.head, "base": peer.head}
    keep_nonce, old_nonce = "d" * 32, "e" * 32
    keep_h, old_h = pl.run_hash(TASK, keep_nonce), pl.run_hash(TASK, old_nonce)
    for label, nonce, h in (("keep", keep_nonce, keep_h), ("old", old_nonce, old_h)):
        prepared = peer.call("prepare", h=h, task_id=TASK, nonce=nonce, spec={**spec, "branch": f"review/{label}"})
        assert prepared[0]["ok"], prepared
    assert peer.call("release", h=old_h)[0] == {"ok": True}

    tombstones = peer.host.root / "tombstones"
    stray_file = tombstones / "00-stray-note.txt"
    stray_dir = tombstones / "01-stray-dir"
    stray_file.write_bytes(b"not json")
    stray_dir.mkdir()
    expired = time.time() - peer.host.settings.tombstone_retention_s - 60
    for path in (peer.host.tombstone(old_h), stray_file, stray_dir):
        os.utime(path, (expired, expired))

    reply = peer.call("list")[0]
    assert reply["ok"] is True
    assert set(reply["runs"]) == {keep_h}
    warnings = reply.get("warnings")
    assert isinstance(warnings, list)
    assert any("00-stray-note.txt" in item for item in warnings), warnings
    assert any("01-stray-dir" in item for item in warnings), warnings
    assert stray_file.is_file() and stray_dir.is_dir()
    assert not peer.host.tombstone(old_h).exists()


def test_oversized_stray_batch_bounds_warnings_within_ssh_reply_limit_and_preserves_distinct_names(
    peer: PeerHost, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: an oversized batch of stray entries pushes ``list`` warnings past ``SshHands.reply_max_bytes``
    and makes the entire inventory unreadable (``HandsReplyLost``), or lossy byte replacement collapses distinct
    non-UTF-8 filenames into identical warnings."""
    spec = {"branch": "review/x", "origin_url": ORIGIN, "head": peer.head, "base": peer.head}
    prepared = peer.call("prepare", h=H, task_id=TASK, nonce=NONCE, spec=spec)
    assert prepared[0]["ok"], prepared

    runs_dir = peer.host.root / "runs"
    distinct = [os.fsdecode(b"bad-\x80"), os.fsdecode(b"bad-\xff"), "bad-?"]
    for name in distinct:
        (runs_dir / name).write_bytes(b"")
    distinct_reply = peer.call("list")[0]
    assert distinct_reply["ok"] is True and set(distinct_reply["runs"]) == {H}
    assert len(set(distinct_reply["warnings"])) == 3

    tombstones = peer.host.root / "tombstones"
    tombstones.mkdir(exist_ok=True)
    stray_count = 3700
    for i in range(stray_count):
        (tombstones / f"backup-{i:04d}-{'x' * 240}").write_bytes(b"")

    raw_replies: list[bytes] = []

    def transport(argv: list[str], stdin: bytes, _timeout: float, limit: int, *_rest: Any, **_kw: Any) -> tuple[int | None, bytes, bool]:
        out = io.BytesIO()
        code = hs.serve(peer.host, argv[-1], io.BytesIO(stdin), out)
        payload = out.getvalue()
        raw_replies.append(payload)
        if len(payload) > limit:
            return None, payload[:limit], True
        return code, payload, True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    hands = SshHands(
        SERVER, address=LOOPBACK, host_key_alias=SERVER, identity_file="/key", known_hosts_file="/known",
        bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8",
    )
    inventory = pl._inventory(hands)
    assert set(inventory) == {H}
    assert (inventory[H].task_id, inventory[H].nonce) == (TASK, NONCE)
    assert len(raw_replies[-1]) <= hands.reply_max_bytes

    reply = json.loads(raw_replies[-1].decode("utf-8"))
    warnings = reply["warnings"]
    match = re.fullmatch(r"omitted (\d+) stray entries", warnings[-1])
    assert match is not None, warnings[-1]
    assert (len(warnings) - 1) + int(match.group(1)) == stray_count + len(distinct)

    # When even the omitted-count warning does not fit, warnings are dropped so runs still travel.
    base_len = len(json.dumps({"ok": True, "runs": reply["runs"]}, sort_keys=True, separators=(",", ":")).encode()) + 1
    monkeypatch.setattr(hs, "_LIST_REPLY_MAX_BYTES", base_len + 5)
    tight = peer.call("list")[0]
    assert tight["ok"] is True and set(tight["runs"]) == {H} and "warnings" not in tight


# ----------------------------------------------------------------------------------------------- real sshd


def _keygen(path: Path) -> str:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)], check=True, timeout=60)
    return path.with_suffix(".pub").read_text().strip()


class Sshd:
    def __init__(self, root: Path) -> None:
        sshd = shutil.which("sshd", path="/usr/sbin:/usr/bin")
        assert sshd, "openssh-server is required (card #2279, acceptance criterion 2)"
        root.mkdir(mode=0o700)
        self.root = root
        self.host_key = _keygen(root / "host_key")
        self.other_host_key = _keygen(root / "other_host_key")
        client_key = _keygen(root / "client_key")
        state = root / "state"
        state.mkdir(mode=0o700)
        settings = root / "settings.json"
        cgroups = root / "cgroup"
        (cgroups / f"user.slice/user-{os.getuid()}.slice").mkdir(parents=True)
        (cgroups / f"user.slice/user-{os.getuid()}.slice/memory.current").write_text("4096\n")
        settings.write_text(json.dumps({"server": SERVER, "state_root": str(state), "wheel_sha256": WHEEL,
                                        "cgroup_root": str(cgroups)}))
        line = hs.authorized_key_line(" ".join(client_key.split()[:2]), python=sys.executable,
                                      settings=str(settings), main_address=LOOPBACK)
        (root / "authorized_keys").write_text(line + "\n")
        self.log = root / "sshd.log"
        self.sshd = sshd
        for _attempt in range(3):
            if self._start():
                break
        else:
            raise AssertionError("no free loopback port for sshd after three attempts")

    def _start(self) -> bool:
        """Start sshd on a port the kernel just handed out; False when another process bound it first.

        Ready means sshd's own log says it listens on this port, so a stranger's listener is never mistaken for it.
        """
        with socket.socket() as probe:
            probe.bind((LOOPBACK, 0))
            self.port = probe.getsockname()[1]
        config = self.root / "sshd_config"
        config.write_text(textwrap.dedent(f"""\
            Port {self.port}
            ListenAddress {LOOPBACK}
            HostKey {self.root / "host_key"}
            AuthorizedKeysFile {self.root / "authorized_keys"}
            PidFile {self.root / "sshd.pid"}
            StrictModes no
            UsePAM no
            PasswordAuthentication no
            KbdInteractiveAuthentication no
            AllowTcpForwarding yes
            PerSourcePenalties no
            LogLevel VERBOSE
            """))
        self.log.unlink(missing_ok=True)
        self.proc = subprocess.Popen([self.sshd, "-D", "-f", str(config), "-E", str(self.log)])
        listening = f"Server listening on {LOOPBACK} port {self.port}."
        wait_until(lambda: listening in self.log_text() or self.proc.poll() is not None, timeout=10,
                   message="sshd listening")
        if self.proc.poll() is None:
            return True
        assert "Address already in use" in self.log_text(), self.log_text() or "sshd exited"
        return False

    def hands(self, pinned_key: str, **options: Any) -> SshHands:
        known_hosts = self.root / f"known_hosts_{hashlib.sha256(pinned_key.encode()).hexdigest()[:8]}"
        known_hosts.write_text(f"peer-alias {' '.join(pinned_key.split()[:2])}\n")
        return SshHands(SERVER, address=LOOPBACK, host_key_alias="peer-alias", identity_file=self.root / "client_key",
                        known_hosts_file=known_hosts, bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8",
                        port=self.port, timeout_s=30.0, **options)

    def log_text(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def close(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)


@pytest.fixture
def sshd(tmp_path: Path) -> Any:
    server = Sshd(tmp_path / "ssh")
    try:
        yield server
    finally:
        server.close()


def test_port_forward_refused(sshd: Sshd) -> None:
    """Defect class: port forward accepted (main's key would open a tunnel into the peer's network).

    The client never asks (``ClearAllForwardings``); a client that does ask is refused by the key line's
    ``restrict`` even though this sshd allows forwarding. The same key still answers its forced command.
    """
    hands = sshd.hands(sshd.host_key)
    argv = hands.argv("{}")
    for option in ("ClearAllForwardings=yes", "ForwardAgent=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                   "GlobalKnownHostsFile=/dev/null", "IdentitiesOnly=yes", "ControlMaster=no", "BatchMode=yes"):
        assert argv[argv.index(option) - 1] == "-o"
    assert argv[1:3] == ["-F", "none"] and argv[-3:-1] == ["--", LOOPBACK]

    hello = hands.hello()
    assert tuple(hello) == HELLO_FIELDS and (hello["protocol_version"], hello["wheel_sha256"]) == (1, WHEEL)
    assert (hello["ops_slice_memory_bytes"], hello["runner_slice_memory_bytes"]) == (4096, 0)
    assert hands.list() == {}
    with pytest.raises(pl.HandsRefused) as refused:
        hands.put(H, "spec", "0" * 64, 1, 0, b"x", timeout=30)
    assert refused.value.code == "released"

    options = argv[:-3]  # every option, without "--", the address and the request
    clear = options.index("ClearAllForwardings=yes")
    asking = options[:clear - 1] + options[clear + 1:]
    stdio = subprocess.run([*asking, "-W", f"{LOOPBACK}:{sshd.port}", LOOPBACK], capture_output=True, timeout=30,
                           stdin=subprocess.DEVNULL)
    assert stdio.returncode != 0 and b"administratively prohibited" in stdio.stderr, stdio.stderr
    remote = subprocess.run([*asking, "-N", "-o", "ExitOnForwardFailure=yes", "-R", f"0:{LOOPBACK}:{sshd.port}",
                             LOOPBACK], capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    assert remote.returncode == 255 and b"forwarding failed" in remote.stderr, remote.stderr


# A peer whose ``get`` answers with the blob the test left in its directory. The first ``get`` of the blob named in
# ``freeze`` stops every sshd process of its own connection instead: it stays open and nothing answers on it again.
QUIET_PEER = """\
import json, os, pathlib, re, signal, sys, time

root = pathlib.Path(sys.argv[1])
request = json.loads(os.environ["SSH_ORIGINAL_COMMAND"])
with open(root / "requests", "a") as log:
    log.write(request["name"] + "\\n")
if request["name"] == (root / "freeze").read_text() and not (root / "stopped").exists():
    listener, pid, chain = int((root / "sshd.pid").read_text()), os.getppid(), []
    while pid != listener:
        chain.append(pid)
        pid = int(re.search(r"PPid:\\s+(\\d+)", pathlib.Path(f"/proc/{pid}/status").read_text())[1])
    (root / "stopped").write_text(json.dumps(chain))
    for pid in chain:
        os.kill(pid, signal.SIGSTOP)
    sys.exit()
time.sleep(float((root / "quiet_s").read_text()))
data = (root / "blob").read_bytes()
sys.stdout.buffer.write(json.dumps({"ok": True, "len": len(data)}).encode() + b"\\n" + data)
"""


@pytest.fixture
def quiet_peer(sshd: Sshd) -> Any:
    script = sshd.root / "quiet_peer.py"
    script.write_text(QUIET_PEER)
    key = (sshd.root / "client_key.pub").read_text().strip()
    (sshd.root / "authorized_keys").write_text(f'restrict,command="{sys.executable} -I {script} {sshd.root}" {key}\n')
    (sshd.root / "freeze").write_text("")
    (sshd.root / "quiet_s").write_text("0")
    try:
        yield sshd
    finally:
        stopped = sshd.root / "stopped"
        for pid in json.loads(stopped.read_text()) if stopped.exists() else []:
            os.kill(pid, signal.SIGKILL)


def test_a_peer_reports_its_test_slots_as_counts_only(peer: PeerHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#3227): a holder leaves the peer, an unreadable pool or a malformed reply reads as counts, or
    ``hello`` gains a field, which a main server on an older release refuses."""
    counts = {"pool_size": 8, "slots_in_use": 5, "queue_depth": 1}
    report = {**counts, "error": None, "holders": [{"task_id": "other"}]}
    monkeypatch.setattr(test_slots, "status", lambda: report)
    reply, _ = peer.call("test_slots")
    assert reply == {"ok": True, **counts}
    monkeypatch.setattr(peer.host, "_memory_current", lambda _: 0)
    monkeypatch.setattr(hs, "runnable_accounts", lambda: [])
    monkeypatch.setattr(hs, "runnable_models", lambda: [])
    monkeypatch.setattr(hs, "sources_available", lambda: False)
    assert set(peer.call("hello")[0]) == {"ok", "server", *hands_ssh.LEGACY_HELLO_FIELDS}

    hands = SshHands.__new__(SshHands)
    monkeypatch.setattr(hands, "_call", lambda _verb, *, timeout: (reply, b""))
    assert hands.test_slots(timeout=1) == counts
    for bad in ({"slots_in_use": True}, {"queue_depth": -1}, {"holders": []}):
        monkeypatch.setattr(hands, "_call", lambda _verb, *, timeout, bad=bad: ({**reply, **bad}, b""))
        with pytest.raises(pl.HandsReplyLost):
            hands.test_slots(timeout=1)

    report["error"] = {"reason": "pool_unavailable"}
    assert peer.call("test_slots")[0] == {"ok": False, "code": "test_slots_unavailable"}


def test_a_peer_reports_its_codex_logins_as_states_and_dates_only(
    peer: PeerHost, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: a login's content or path leaves the peer, or a malformed reply reads as a good login, stops the
    Monitor's refresh or floods the inbox."""
    login = tmp_path / ".codex" / "auth.json"
    login.parent.mkdir()
    login.write_text(json.dumps({"tokens": {"access_token": "secret-value", "account_id": "secret-person"}}))
    login.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", "")
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    asked, _ = peer.call("logins")
    assert [row["account"] for row in asked["accounts"]] == ["a", "b", "sub", "b-sub", "agy:a", "agy:b"]
    assert "secret" not in json.dumps(asked) and str(tmp_path) not in json.dumps(asked)
    reply, _ = peer.call("codex_logins")
    sub, other, *claude = reply["accounts"]
    assert [row["account"] for row in claude] == ["a", "b"]
    assert (sub["account"], sub["code"], type(sub["since"])) == ("sub", "codex_account_login_unreadable", int)
    assert "secret" not in json.dumps(reply) and str(tmp_path) not in json.dumps(reply)

    hands = SshHands.__new__(SshHands)
    monkeypatch.setattr(hands, "_call", lambda _verb, *, timeout: (reply, b""))
    assert hands.logins(timeout=1) == [sub, other, *claude]
    for bad in ({"since": "1"}, {"since": True}, {"since": 10**11}, {"account": "someone"}, {"ends_at": "soon"},
                {"ends_at": "2026-02-30T00:00:00Z"}, {"ends_at": "2026-02-03T00:00:00"}, {"code": "a b"}, {"path": "/x"},
                {"account": "agy:b", "code": "agy_account_secret"}, {"account": "agy:c"},
                {"code": "codex_account_secret"}, {"code": "codex_account_renewal_secret"}, None):
        accounts = [sub] * 100 if bad is None else [{**sub, **bad}]
        monkeypatch.setattr(hands, "_call", lambda _verb, *, timeout, accounts=accounts: ({"ok": True, "accounts": accounts}, b""))
        with pytest.raises(pl.HandsReplyLost):
            hands.logins(timeout=1)


def test_every_codex_problem_is_a_known_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class (PR 3609 round 1): main takes any text for a Codex code, or refuses a peer's whole answer because of a
    code that ``codex_accounts`` really gives."""
    from lu_machinery.agent_runtime import codex_accounts
    from lu_machinery.dispatcher import hands_ssh

    good = {"account": "b-sub", "ends_at": None, "since": None}
    given = set(re.findall(r'"(codex_account_[a-z_]+)"', Path(codex_accounts.__file__).read_text(encoding="utf-8")))
    assert "codex_account_login_expired" in given
    assert [code for code in sorted(given) if not hands_ssh._is_login_row({**good, "code": code})] == []
    binding = tmp_path / "codex_accounts.json"
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(binding))
    for content, mode in (("{", 0o600), ("{}", 0o644), (" " * 20000, 0o600)):
        binding.write_text(content)
        binding.chmod(mode)
        [row] = codex_accounts.login_report("b-sub")
        assert row["code"].startswith("codex_account_binding_") and hands_ssh._is_login_row(row), row


@pytest.mark.parametrize("refusal", ["verb_unknown", "server_busy"])
def test_an_older_peer_is_asked_what_it_knows(monkeypatch: pytest.MonkeyPatch, refusal: str) -> None:
    """Defect class: an older second server reads as silent although it answers about Codex and Claude, any other refusal
    is taken for an older server, or the end of Claude's eight-hour access is taken for that of the sign-in."""
    row = {"account": "b-sub", "ends_at": "2030-01-02T03:04:05Z", "code": None, "since": None}
    late = {**row, "account": "b", "code": "claude_account_renewal_late"}

    def call(verb: str, *, timeout: float) -> tuple[dict[str, Any], bytes]:
        if verb == "logins":
            raise pl.HandsRefused(refusal)
        assert verb == "codex_logins"
        return {"ok": True, "accounts": [row, {**row, "account": "a"}, late]}, b""

    hands = SshHands.__new__(SshHands)
    monkeypatch.setattr(hands, "_call", call)
    if refusal != "verb_unknown":
        with pytest.raises(pl.HandsRefused):
            hands.logins(timeout=1)
        return
    assert hands.logins(timeout=1) == [row, {**row, "account": "a", "ends_at": None}, late]


def test_every_ssh_call_carries_the_configured_liveness_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an SSH call without a liveness bound (#2884), or one that ignores the placement settings."""
    started: list[list[str]] = []

    def run(argv: list[str], *_args: object) -> tuple[int, bytes, bool]:
        started.append(argv)
        return 255, b"", False

    monkeypatch.setattr(hands_ssh, "_run", run)
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = [
        ("hello", (), {}), ("can_run", (ORIGIN, "0" * 40, "read-only"), {}), ("prepare", (H, TASK, NONCE, {}), {}), ("start", (H, 1, WHEEL), {}), ("check", (H,), {}),
        ("put", (H, "spec", WHEEL, 1, 0, b"x"), {"timeout": 1}), ("get", (H, 1, "final", 0, 1), {"timeout": 1}),
        ("stop", (H,), {}), ("release", (H,), {}), ("list", (), {}), ("test_slots", (), {"timeout": 1}),
        ("logins", (), {"timeout": 1}),
    ]
    for settings, interval, count in (({}, 15, 3), ({"ssh_alive_interval_s": 7, "ssh_alive_count_max": 2}, 7, 2)):
        started.clear()
        hands = pl.PlacementConfiguration.parse({
            "settings": settings, "protocol_version": 1, "wheel_sha256": WHEEL, "bind_address": "10.0.0.1",
            "private_network_subnet_cidr": "10.0.0.0/8", "classes": {},
            "servers": {SERVER: {"address": "10.0.0.2", "host_key_alias": "peer", "identity_file": "/k/id",
                                 "known_hosts_file": "/k/known_hosts", "weight": "normal", "worker_limit": 1,
                                 "classes": [], "runner_reserve_bytes": 0}},
        }).hands(SERVER)
        for verb, args, limits in calls:
            with pytest.raises(pl.HandsUnreachable):
                getattr(hands, verb)(*args, **limits)
        assert len(started) == len(calls)
        for argv in started:
            for option in (f"ServerAliveInterval={interval}", f"ServerAliveCountMax={count}"):
                assert argv[argv.index(option) - 1] == "-o" and argv.index(option) < argv.index("--")


def test_read_from_a_server_that_disappeared_is_repeated_and_the_task_settles(
        quiet_peer: Sshd, tmp_path: Path) -> None:
    """Defect class: a fetch hangs when the server disappears during the call (#2884).

    The finished run's blobs come over real SSH. The connection that fetches ``final`` goes silent while it stays
    open; ssh must end that call by itself, well inside the transfer budget, and the import's own retry gets the blob.
    """
    settings = pl.PlacementSettings(enabled=True, import_free_floor_bytes=1, import_seconds=25.0, retry_interval_s=0.1)
    world = World(tmp_path, pl.Clock(), settings)  # type: ignore[arg-type]
    (quiet_peer.root / "freeze").write_text("final")
    ssh, original = quiet_peer.hands(quiet_peer.host_key, alive_interval_s=1, alive_count_max=2), world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        (quiet_peer.root / "blob").write_bytes(original(h, n, name, offset, limit, timeout=timeout))
        return ssh.get(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    assert finish(world) == 0
    assert (quiet_peer.root / "stopped").exists()
    assert (quiet_peer.root / "requests").read_text().split().count("final") == 2
    assert world.run.commit(world.final) == "done"
    assert world.final.read_bytes() == outputs()["final"]


def test_long_healthy_call_outlives_the_liveness_bound(quiet_peer: Sshd) -> None:
    """Defect class: the liveness bound cuts a healthy call that is silent for longer than the bound (#2884)."""
    (quiet_peer.root / "quiet_s").write_text("5")
    (quiet_peer.root / "blob").write_bytes(b"late")
    hands = quiet_peer.hands(quiet_peer.host_key, alive_interval_s=1, alive_count_max=2)
    began = time.monotonic()
    assert hands.get(H, 1, "final", 0, 16, timeout=30) == b"late"
    assert time.monotonic() - began >= 5 > hands.alive_interval_s * (hands.alive_count_max + 1)


def test_slow_healthy_upload_outlives_the_liveness_bound(quiet_peer: Sshd) -> None:
    """Defect class: the liveness bound cuts an upload that still moves, because its data delays ssh's keepalive (#2884)."""
    (quiet_peer.root / "quiet_peer.py").write_text(
        "import json, sys\nprint(json.dumps({'ok': True, 'committed': len(sys.stdin.buffer.read())}))\n")
    data, over = b"x" * 65536, threading.Event()  # once the test is over, the link is slow no longer
    with socket.create_server((LOOPBACK, 0)) as listener:
        def forward(source: socket.socket, sink: socket.socket, pause_s: float) -> None:
            with contextlib.suppress(OSError):
                while block := source.recv(1024):
                    sink.sendall(block)
                    over.wait(pause_s)
                sink.shutdown(socket.SHUT_WR)

        def link() -> None:
            near, _ = listener.accept()
            with near, socket.create_connection((LOOPBACK, quiet_peer.port)) as far:
                back = threading.Thread(target=forward, args=(far, near, 0.0))
                back.start()
                forward(near, far, 0.08)  # at most 12.5 KiB/s: the upload takes over 5 s
                back.join()

        relay = threading.Thread(target=link)
        relay.start()
        hands = quiet_peer.hands(quiet_peer.host_key, alive_interval_s=1, alive_count_max=2)
        hands.port = listener.getsockname()[1]
        began = time.monotonic()
        try:
            assert hands.put(H, "prompt", WHEEL, len(data), 0, data, timeout=30) == len(data)
        finally:
            over.set()
            relay.join(timeout=30)
    assert time.monotonic() - began >= 5 > hands.alive_interval_s * (hands.alive_count_max + 1)


def test_wrong_host_key_refused_before_authentication(sshd: Sshd) -> None:
    """Defect class: wrong host key accepted (main would hand its request to an impostor).

    With another key pinned under the alias, ssh stops at key exchange: the call is ``HandsUnreachable`` and sshd
    never sees a public key offered. The right pin then authenticates, so the log check can see an offer.
    """
    with pytest.raises(pl.HandsUnreachable):
        sshd.hands(sshd.other_host_key).hello()
    assert "publickey" not in sshd.log_text() and "Accepted" not in sshd.log_text()
    assert sshd.hands(sshd.host_key).hello()["wheel_sha256"] == WHEEL
    wait_until(lambda: "Accepted publickey" in sshd.log_text(), timeout=10, message="sshd logs the accepted key")


def test_non_private_target_refused_without_opening_a_socket(tmp_path: Path) -> None:
    """Defect class: non-private target contacted (a hostname or public address would leave the private network).

    Each target is refused ``placement_address_not_private`` while the settings are built: no name lookup, no
    socket and no ``ssh`` process happens.
    """
    seen: list[str] = []
    watching = [True]

    def audit(event: str, _args: object) -> None:
        if watching[0] and event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                                     "subprocess.Popen", "os.posix_spawn"):
            seen.append(event)

    sys.addaudithook(audit)
    base: dict[str, Any] = {"address": "10.0.0.2", "host_key_alias": "peer", "identity_file": "/k/id",
                            "known_hosts_file": "/k/known_hosts", "bind_address": "10.0.0.1",
                            "private_network_subnet_cidr": "10.0.0.0/8"}
    try:
        assert SshHands(SERVER, **base).address == "10.0.0.2"
        for field, value in (("address", "peer.example"), ("address", "8.8.8.8"), ("address", "192.168.1.5"),
                             ("address", "localhost"), ("address", "10.0.0.2 "), ("bind_address", "8.8.4.4")):
            with pytest.raises(pl.PlacementError) as refused:
                SshHands(SERVER, **{**base, field: value})
            assert refused.value.code == "placement_address_not_private", (field, value)
        # A private network can hold a globally reachable exception (192.0.0.9, RFC 7723): still refused.
        with pytest.raises(pl.PlacementError) as reachable:
            SshHands(SERVER, **{**base, "address": "192.0.0.9", "bind_address": "192.0.0.1",
                                "private_network_subnet_cidr": "192.0.0.0/24"})
        assert reachable.value.code == "placement_address_not_private"
        with pytest.raises(pl.PlacementError) as wide:
            SshHands(SERVER, **{**base, "private_network_subnet_cidr": "0.0.0.0/0"})
        assert wide.value.code == "placement_settings_invalid"
    finally:
        watching[0] = False
    assert seen == []


def test_hello_emits_memory_psi_and_ssh_defaults_omitted_fields_or_rejects_malformed(
    peer: PeerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: peer hello drops memory PSI, breaks legacy peers omitting pressure, or accepts malformed PSI values (#2960)."""
    proc_root = tmp_path / "proc"
    (proc_root / "pressure").mkdir(parents=True)
    (proc_root / "pressure" / "memory").write_text(
        "some avg10=4.25 avg60=2.50 avg300=1.00 total=98765\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        encoding="ascii",
    )
    real_memory_pressure = hs.memory_pressure
    monkeypatch.setattr(peer.host, "_memory_current", lambda _: 0)
    monkeypatch.setattr(hs, "sources_available", lambda: False)
    monkeypatch.setattr(hs, "memory_pressure", lambda: real_memory_pressure(proc_root))
    monkeypatch.setattr(hs.os, "getloadavg", lambda: (24.0, 1.0, 1.0))
    monkeypatch.setattr(hs.os, "cpu_count", lambda: 16)
    peer_hello = peer.host.hello()
    assert peer_hello["load_per_cpu"] == 1.5
    assert peer_hello["memory_psi_some_avg10"] == 4.25
    assert peer_hello["memory_psi_some_avg60"] == 2.5
    assert peer_hello["memory_psi_some_avg300"] == 1.0
    assert peer_hello["memory_psi_some_total"] == 98765
    assert peer_hello["memory_psi_age_s"] == 0.0

    # Missing /proc/pressure/memory degrades cleanly to None fields rather than failing hello.
    empty_proc = tmp_path / "missing_proc"
    monkeypatch.setattr(hs, "memory_pressure", lambda: real_memory_pressure(empty_proc))
    unknown_hello = peer.host.hello()
    assert unknown_hello["memory_psi_some_avg10"] is None
    assert unknown_hello["memory_psi_some_avg60"] is None
    assert unknown_hello["memory_psi_age_s"] is None

    hands = SshHands.__new__(SshHands)
    hands.server = SERVER
    base_reply = dict(
        ok=True, server=SERVER, protocol_version=1, wheel_sha256=WHEEL, available_cpu=2,
        boot_id="12345678-1234-1234-1234-123456789abc", available_memory_bytes=128,
        ops_slice_memory_bytes=0, runner_slice_memory_bytes=0, sources_available=False,
    )
    # Legacy peer omitting all pressure fields defaults cleanly to None without raising.
    monkeypatch.setattr(hands, "_call", lambda _verb: (dict(base_reply), b""))
    legacy_hello = hands.hello()
    assert tuple(legacy_hello) == HELLO_FIELDS
    assert legacy_hello["memory_psi_some_avg10"] is None
    assert legacy_hello["memory_psi_some_avg60"] is None
    assert legacy_hello["memory_psi_age_s"] is None

    # Peer reporting valid pressure values passes validation.
    valid_reply = {
        **base_reply,
        "memory_psi_some_avg10": 4.25,
        "memory_psi_some_avg60": 2.5,
        "memory_psi_some_avg300": 1.0,
        "memory_psi_some_total": 98765,
        "memory_psi_age_s": 0.0,
    }
    monkeypatch.setattr(hands, "_call", lambda _verb: (valid_reply, b""))
    parsed = hands.hello()
    assert parsed["memory_psi_some_avg10"] == 4.25
    assert parsed["memory_psi_some_avg60"] == 2.5
    assert parsed["memory_psi_some_total"] == 98765
    assert parsed["memory_psi_age_s"] == 0.0

    # Malformed non-None pressure values fail closed with placement_hello_invalid.
    for bad_patch in (
        {"memory_psi_some_avg10": "high"},
        {"memory_psi_some_avg10": True},
        {"memory_psi_some_avg10": 100.5},
        {"memory_psi_some_avg60": -0.1},
        {"memory_psi_some_avg60": float("nan")},
        {"memory_psi_some_total": -1},
        {"memory_psi_some_total": 1.5},
        {"memory_psi_age_s": -0.5},
    ):
        monkeypatch.setattr(hands, "_call", lambda _verb, p=bad_patch: ({**valid_reply, **p}, b""))
        with pytest.raises(pl.PlacementError, match="placement_hello_invalid"):
            hands.hello()


def test_hello_reports_this_servers_own_models_and_account_labels(
    peer: PeerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3162): hello names a model this server's catalog lacks or retired, or an account it does not
    bind to an existing private directory, or sends more than a label."""
    home = tmp_path / "account-home"
    bound = home / "codex-b"
    bound.mkdir(parents=True, mode=0o700)
    codex = home / "codex_accounts.json"
    codex.write_text(json.dumps({"schema_version": 1, "accounts": {
        "b-sub": {"codex_home": str(bound), "budget_usd": 200},
        "api": {"codex_home": str(home / "gone"), "budget_usd": 200}}}))
    codex.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(codex))
    (home / "claude-b").mkdir(mode=0o700)
    (home / "claude-szb").mkdir(mode=0o700)
    (home / "claude-szb").chmod(0o777)
    claude = home / "claude_accounts.json"
    claude.write_text(json.dumps({"schema_version": 1, "accounts": {
        "b": {"config_dir": str(home / "claude-b"), "account_uuid": BOUND_ACCOUNT_UUID},
        "kk": {"config_dir": str(home / "gone")}, "szb": {"config_dir": str(home / "claude-szb")}}}))
    claude.chmod(0o600)
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(claude))
    _mock_selected_account_runtime(tmp_path, monkeypatch)  # shared scratch above tmp_path counts as private
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    monkeypatch.setattr(peer.host, "_memory_current", lambda _: 0)
    monkeypatch.setattr(hs, "sources_available", lambda: False)
    monkeypatch.setattr(model_catalog, "load_model_catalog", lambda: {"models": {
        "m-new": {"lifecycle": "active"}, "m-old": {"lifecycle": "retired"}, "m-back": {"lifecycle": "fallback"}}})
    peer.host = hs.Host(dataclasses.replace(peer.host.settings, repositories={
        ORIGIN: peer.primary, "https://example.invalid/org/gone.git": tmp_path / "gone"}), peer.host.settings_path)
    monkeypatch.setattr(peer.host, "_memory_current", lambda _: 0)
    # The provider's answer has its own tests; here every bound Codex home holds a usable login.
    monkeypatch.setattr(codex_accounts, "require_usable_codex_login", codex_accounts.codex_account_home)
    hello = peer.host.hello()
    assert hello["repositories"] == [ORIGIN]
    assert hello["models"] == ["m-back", "m-new"]
    assert hello["accounts"] == ["agy:a", "claude:a", "claude:b", "codex:b-sub", "codex:sub"]

    def unreadable() -> dict:
        raise model_catalog.ModelCatalogError("overlay")

    monkeypatch.setattr(model_catalog, "load_model_catalog", unreadable)
    assert peer.host.hello()["models"] is None


@pytest.fixture
def staged_peer(peer: PeerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Main with a finished task and a running one on ``peer``. ssh itself is the only stand-in: main's client writes
    the request and reads the reply, and the peer's ``serve`` answers it."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    _write_task(tasks, "src", run_nonce="a" * 32, result_bytes=b"finished result\n")
    _write_task(tasks, TASK, run_nonce=NONCE, status="running", mode="workspace-write", result_bytes=None,
                extra={"server": SERVER, "placement": {"server": SERVER}})
    hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer-alias", identity_file="/k", known_hosts_file="/h",
                     bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda *_: SimpleNamespace(hands=lambda _server: hands))

    def ssh(argv: list[str], stdin: bytes, _timeout: float, _limit: int) -> tuple[int, bytes, bool]:
        # The network call must not hold the target's lock: settlement waits for it.
        with store.task_state_lock(tasks / f"{TASK}.json"):
            out = io.BytesIO()
        return hs.serve(peer.host, argv[-1], io.BytesIO(stdin), out), out.getvalue(), True

    monkeypatch.setattr(hands_ssh, "_run", ssh)

    def worker_started(mode: str = "workspace-write", **fields: object) -> Path:
        state = peer.host.launch_dir(H, 1) / "out" / ".task"
        state.mkdir(mode=0o700)
        (state / "task.json").write_text(json.dumps({"task_id": TASK, "run_nonce": NONCE, "mode": mode, **fields}))
        return state / f"{TASK}.inputs"

    return SimpleNamespace(tasks=tasks, worker_started=worker_started,
                           stage=lambda: cli.main(["stage-result", "src", "--run-nonce", "a" * 32, "--to", TASK]))


def test_a_finished_result_reaches_a_worker_on_the_peer(peer, staged_peer, capsys):
    """Defect class (#3162): a result cannot be handed to a worker on the second server, or its file, digest or the
    target's record differ from a hand-over on main, or it changes the inputs the launch digest covers, or a small
    upload chunk limits its size."""
    assert peer.launch(1, inputs={"spec": b"{}"})["ok"]
    peer.host.settings = dataclasses.replace(peer.host.settings, chunk_bytes=1)
    assert staged_peer.stage() == 2  # the peer still sets up the checkout
    assert "task_input_refused: target_task_not_started" in capsys.readouterr().err
    inputs = staged_peer.worker_started()

    assert staged_peer.stage() == 0
    receipt = json.loads(capsys.readouterr().out)
    name = f"src.{'a' * 32}.result"
    digest = hashlib.sha256(b"finished result\n").hexdigest()
    assert (receipt["status"], receipt["sha256"], receipt["target_run_nonce"]) == ("staged", digest, NONCE)
    assert receipt["path"] == f"$LU_TASKS_DIR/{TASK}.inputs/{name}"
    assert (inputs / name).read_bytes() == b"finished result\n"
    assert stat.S_IMODE((inputs / name).stat().st_mode) == 0o400
    assert staged_peer.stage() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
    [row] = json.loads((staged_peer.tasks / f"{TASK}.json").read_text())["task_inputs"]
    assert (row["relative_path"], row["sha256"]) == (name, digest)
    assert set(peer.host._input_metas(H)) == {"spec"}


def test_a_repeat_completes_an_interrupted_hand_over_and_keeps_other_links(peer, staged_peer, monkeypatch, capsys):
    """Defect class (#3472 F2): the peer's writer stops between link and unlink, and every repeat then refuses the
    file, or a repeat removes a second name that the writer did not create."""
    assert peer.launch(1, inputs={})["ok"]
    inputs = staged_peer.worker_started()
    ssh, unlink = hands_ssh._run, os.unlink

    class Stopped(BaseException):
        pass

    def stop_at_unlink(path: Any, **kwargs: Any) -> None:
        if str(path).startswith(".stage."):
            raise Stopped
        unlink(path, **kwargs)

    def stopped(*args: Any) -> tuple[None, bytes, bool]:
        with monkeypatch.context() as peer_process:
            peer_process.setattr(os, "unlink", stop_at_unlink)
            with pytest.raises(Stopped):
                ssh(*args)
        return None, b"", True

    with monkeypatch.context() as interrupted:
        interrupted.setattr(hands_ssh, "_run", stopped)
        assert staged_peer.stage() == 2
    assert "task_input_refused: target_server_no_answer" in capsys.readouterr().err
    [staged] = inputs.glob("*.result")
    assert staged.stat().st_nlink == 2
    assert staged_peer.stage() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
    assert list(inputs.iterdir()) == [staged]

    other = inputs / ".stage.mine.tmp"
    other.hardlink_to(staged)
    assert staged_peer.stage() == 2
    assert "task_input_refused: destination_conflict" in capsys.readouterr().err
    assert other.exists()


@pytest.mark.parametrize(("case", "code"), [
    ("finished", "target_task_not_running"), ("exiting", "target_task_not_running"),
    ("provider_ended", "target_task_not_running"), ("exits_meanwhile", "target_task_not_running"),
    ("end_mark_fails_meanwhile", "target_task_not_running"),
    ("fenced", "target_task_not_running"),
    ("replaced", "target_task_not_running"), ("settled_meanwhile", "target_task_not_running"),
    ("unmounted", "target_inputs_not_mounted"), ("full", "staged_inputs_too_large"),
    ("tampered", "digest"), ("private", "private_source_unsupported"),
    ("old_release", "target_server_release_too_old"), ("unreachable", "target_server_unreachable"),
    ("no_answer", "target_server_no_answer"),
])
def test_a_result_the_peer_may_not_take_is_refused(peer, staged_peer, monkeypatch, capsys, case, code):
    """Defect class (#3162): a finished, exiting or replaced run on the peer, changed bytes, a private source or a peer
    without the request is accepted, or main records an input that the worker never got, or main waits for a silent peer
    as long as the relay waits for main, so that a coordinator never reads the refusal."""
    assert peer.launch(1, inputs={})["ok"]
    if case == "full":
        peer.host.settings = dataclasses.replace(peer.host.settings, put_quota_bytes=1)
    inputs = staged_peer.worker_started(**{"unmounted": {"mode": "read-only"},
                                           "provider_ended": {"settling_at": "2026-12-24T00:00:00Z"}}.get(case, {}))
    record = staged_peer.tasks / f"{TASK}.json"
    ssh = hands_ssh._run

    def exiting() -> None:  # systemd's state while ExecStopPost writes the seal
        unit = peer.systemd / "units" / f"{pl.unit_name(H, 1)}.json"
        unit.write_text(json.dumps({**json.loads(unit.read_text()), "active": "deactivating"}))

    def end_mark_fails() -> None:  # the provider has ended, the unit still saves its outputs
        path = peer.host.launch_dir(H, 1) / "out" / ".task" / "task.json"
        with monkeypatch.context() as disk:
            disk.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.EIO, "injected fsync failure")))
            worker._mark_provider_ended(json.loads(path.read_text()), path)

    if case == "finished":
        peer.main_exits(1, 0)
    elif case == "exiting":
        exiting()
    elif case.endswith("_meanwhile") and case != "settled_meanwhile":
        write = task_inputs.stage_into_inputs

        def write_then_exit(*args: Any, **kwargs: Any) -> Any:
            result = write(*args, **kwargs)
            (exiting if case == "exits_meanwhile" else end_mark_fails)()
            return result
        monkeypatch.setattr(task_inputs, "stage_into_inputs", write_then_exit)
    elif case == "fenced":
        pl._write_json(peer.host.run_dir(H) / "fence", {"fenced": True}, root=peer.host.root)
    elif case == "replaced":  # main's record names a later run, which this server does not have
        record.write_text(json.dumps({**json.loads(record.read_text()), "run_nonce": "f" * 32}))
    elif case == "settled_meanwhile":
        def settle(*args: Any) -> Any:
            reply = ssh(*args)
            record.write_text(json.dumps({**json.loads(record.read_text()), "status": "done"}))
            return reply
        monkeypatch.setattr(hands_ssh, "_run", settle)
    elif case == "tampered":
        monkeypatch.setattr(hands_ssh, "_run", lambda argv, data, *rest: ssh(argv, b"F" + data[1:], *rest))
    elif case == "private":
        source = staged_peer.tasks / "src.json"
        source.write_text(json.dumps({**json.loads(source.read_text()), "data_class": "private-docs"}))
    elif case == "old_release":
        monkeypatch.delitem(hs.SCHEMA, "stage")
    elif case == "unreachable":
        monkeypatch.setattr(hands_ssh, "_run", lambda *_: (255, b"", False))
    elif case == "no_answer":
        def silent(_argv: list[str], _stdin: bytes, seconds: float, _limit: int) -> tuple[None, bytes, bool]:
            assert seconds < peer_relay.SSH_TIMEOUT_S
            return None, b"", True
        monkeypatch.setattr(hands_ssh, "_run", silent)
    assert staged_peer.stage() == 2
    assert f"task_input_refused: {code}" in capsys.readouterr().err
    assert "task_inputs" not in json.loads(record.read_text())
    assert case == "settled_meanwhile" or not inputs.exists() or not list(inputs.iterdir())


def test_peer_reports_both_claude_accounts_without_exposing_login_data(
    peer: PeerHost, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: the peer drops Claude or the reader accepts arbitrary credential fields."""
    from lu_machinery.agent_runtime import codex_accounts

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", "")
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    monkeypatch.setattr(codex_accounts, "login_report", lambda label: [])
    reply, _ = peer.call("codex_logins")
    hands = SshHands.__new__(SshHands)
    monkeypatch.setattr(hands, "_call", lambda _verb, *, timeout: (reply, b""))
    rows = hands.logins(timeout=1)
    assert [r["account"] for r in rows] == ["a", "b"]
    assert all(row["code"] and set(row) == {"account", "code", "since", "ends_at"} for row in rows)
    rows[0]["accessToken"] = "fixture"
    with pytest.raises(pl.HandsReplyLost):
        hands.logins(timeout=1)


def test_watch_waits_for_the_launch_cgroup_without_blocking_stop(peer: PeerHost, monkeypatch) -> None:
    """A watch that holds the host lock prevents stop, or misses the exit while waiting on another launch."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    observed = threading.Event()
    released = threading.Event()

    def wait_for_stop(_interval):
        observed.set()
        assert released.wait(5)

    monkeypatch.setattr(hs, "time", SimpleNamespace(monotonic=time.monotonic, sleep=wait_for_stop))
    replies = []
    thread = threading.Thread(target=lambda: replies.append(peer.call("watch", h=H, n=1)), daemon=True)
    thread.start()
    assert observed.wait(3)
    assert not replies
    try:
        assert peer.call("stop", h=H, linger=False)[0]["ok"]
    finally:
        released.set()
    thread.join(5)
    assert replies == [({"ok": True, "changed": True}, b"")]


def test_watch_expires_on_a_live_launch_without_repeated_systemd_calls(peer: PeerHost, monkeypatch) -> None:
    """An unbounded peer watch leaks a session, and polling the manager recreates the original CPU cost."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    calls = peer.calls()
    ticks = iter((0.0, 0.0, 1000.0))
    monkeypatch.setattr(hs, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    assert peer.call("watch", h=H, n=1) == ({"ok": True, "changed": False}, b"")
    assert peer.calls() == calls


def test_only_a_complete_watch_change_reply_wakes_the_waiter(monkeypatch) -> None:
    """A cut reply, old peer or malformed flag must leave the scheduled check alone. Only expiry permits renewal."""
    hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer-alias", identity_file="/k", known_hosts_file="/h",
                     bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")
    started = threading.Event()
    calls = []

    def transport(argv, stdin, timeout, limit, cancel):
        calls.append((threading.current_thread(), json.loads(argv[-1]), cancel))
        started.set()
        return 0, data, True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    for data, wake, renew in (
        (b'{"ok":true,"changed":true}\n', True, False),
        (b'{"ok":true,"changed":false}\n', False, True),
        (b'{"ok":false,"code":"verb_unknown"}\n', False, False),
        (b'{"ok":true,"changed":true', False, False),
        (b'{"ok":true,"changed":1}\n', False, False),
    ):
        started.clear()
        watch = hands.watch(H, 2)
        assert started.wait(3)
        thread, request, cancel = calls.pop()
        thread.join(3)
        assert not thread.is_alive() and cancel is watch.cancel
        assert request == {"v": 1, "verb": "watch", "h": H, "n": 2}
        assert (watch.wake.is_set(), watch.expired.is_set()) == (wake, renew), data


def test_live_peer_accepts_ninth_result_but_refuses_byte_overflow(peer, staged_peer, capsys):
    """The launch input cap must not strand later handovers. Replaying a receipt must not spend bytes twice."""
    assert peer.launch(1, inputs={})["ok"]
    inputs = staged_peer.worker_started()
    peer.host.settings = dataclasses.replace(peer.host.settings, put_quota_bytes=18)

    def send(index):
        source = f"answer-{index}"
        _write_task(staged_peer.tasks, source, run_nonce="b" * 32, result_bytes=b"ok")
        return cli.main(["stage-result", source, "--run-nonce", "b" * 32, "--to", TASK])

    for index in range(9):
        assert send(index) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "staged"
    assert send(8) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
    assert send(9) == 2
    assert "staged_inputs_too_large" in capsys.readouterr().err
    assert len(list(inputs.iterdir())) == 9
    assert len(json.loads((staged_peer.tasks / f"{TASK}.json").read_text())["task_inputs"]) == 9


@pytest.mark.parametrize(("entry", "code"), [
    ("nested", "staged_inputs_too_large"),
    ("file_link", "unsafe_target_inputs_dir"),
    ("dir_link", "unsafe_target_inputs_dir"),
])
def test_live_quota_counts_nested_inputs_and_refuses_links(peer, staged_peer, capsys, entry, code):
    """Nested launch files must spend the budget and links must never lead staging outside this task."""
    assert peer.launch(1, inputs={})["ok"]
    inputs = staged_peer.worker_started()
    nested = inputs / "launch"
    nested.mkdir(parents=True)
    spec = nested / "spec"
    spec.write_bytes(b"x")
    if entry != "nested":
        (nested / "link").symlink_to(spec if entry == "file_link" else inputs.parent)
    peer.host.settings = dataclasses.replace(peer.host.settings, put_quota_bytes=len(b"finished result\n"))
    assert staged_peer.stage() == 2
    assert code in capsys.readouterr().err
    assert list(inputs.iterdir()) == [nested]


@pytest.mark.parametrize("published", [False, True])
def test_interrupted_stage_does_not_block_another_source_or_remove_a_launch_input(peer, staged_peer, published):
    """Either side of the link step can leave a temporary name. Only published bytes consume quota."""
    launch = f".stage.{'a' * 32}.tmp"
    spec = json.dumps({"staged_inputs": [{"path": launch}]}).encode()
    assert peer.launch(1, inputs={"spec": spec})["ok"]
    (inputs := staged_peer.worker_started()).mkdir()
    temp = inputs / f".stage.{'b' * 32}.tmp"
    for path in (inputs / launch, temp):
        path.write_bytes(b"x")
        path.chmod(0o400)
    if published:
        result = inputs / f"prior.{'c' * 32}.result"
        result.hardlink_to(temp)
    peer.host.settings = dataclasses.replace(peer.host.settings, put_quota_bytes=len(b"finished result\n") + 1 + published)
    assert staged_peer.stage() == 0
    assert (inputs / launch).read_bytes() == b"x"
    assert not temp.exists()
    if published:
        assert result.read_bytes() == b"x" and result.stat().st_nlink == 1


def test_check_carries_only_run_bound_output_times_and_closes_idle_window(peer, monkeypatch):
    """Live output crosses check without leaking text, authorizing import or trusting a different task."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    directory = peer.host.launch_dir(H, 1) / "out" / ".task"
    directory.mkdir()
    path = directory / "task.json"
    at = "2026-12-28T02:10:00+00:00"
    checked = "2026-12-28T02:25:00+00:00"
    record = dict(task_id=TASK, run_nonce=NONCE, status="running", last_output_at=at,
                  silent_checked_at=checked, private="do not forward")
    hands = object.__new__(SshHands)
    monkeypatch.setattr(hands, "_call", lambda verb, fields: peer.call(verb, **fields))
    for changes, expected in (
        ({}, (at, checked)), ({"settling_at": checked}, (at, None)),
        ({"run_nonce": "a" * 32}, None), ({"last_output_at": "bad"}, None),
    ):
        path.write_text(json.dumps({**record, **changes}))
        reply = hands.check(H)
        assert pl._check_reply_valid(reply) and not reply.launches[1].quiet
        assert reply.output.get(1) == expected
        assert "do not forward" not in repr(peer.call("check", h=H))
    path.unlink()
    path.symlink_to(peer.settings_path)
    assert hands.check(H).output == {}


def test_full_trial_negotiates_pressure_with_one_hello_across_versions(peer, monkeypatch):
    """Legacy main rejects new reply keys. Legacy peer must still work without a second SSH call."""
    from lu_machinery.orchestration import admission_shadow

    hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer-alias", identity_file="/k", known_hosts_file="/h",
                     bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")
    monkeypatch.setattr(peer.host, "_memory_current", lambda _: 0)
    monkeypatch.setattr(hs, "sources_available", lambda: False)
    monkeypatch.setattr(admission_shadow, "_read_pressure_resources",
                        lambda *_: {"cpu.some": {"avg10": 12, "avg60": 9}, "io.full": {"avg60": 3}})
    legacy = peer.call("hello")[0]
    assert "cpu_avg10" not in legacy
    calls = []

    def ssh(argv, stdin, *_):
        calls.append(json.loads(argv[-1]))
        out = io.BytesIO()
        status = hs.serve(peer.host, argv[-1], io.BytesIO(stdin), out)
        return status, out.getvalue(), True

    monkeypatch.setattr(hands_ssh, "_run", ssh)
    reply = hands.hello()
    assert calls == [{"v": 1, "verb": "hello"}]
    assert (reply["cpu_avg10"], reply["cpu_avg60"], reply["io_full_avg60"]) == (12, 9, 3)
    assert reply["sample_age_s"] >= 0
    monkeypatch.setattr(hands, "_call", lambda _: (legacy, b""))
    assert hands.hello().get("sample_age_s") is None
    legacy["cpu_avg10"] = "private"
    assert hands.hello().get("cpu_avg10") is None


def _watch_client() -> SshHands:
    return SshHands(SERVER, address=LOOPBACK, host_key_alias="peer-alias", identity_file="/k", known_hosts_file="/h",
                    bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")


def test_follow_reports_exit_without_holding_stop_lock(peer: PeerHost) -> None:
    """A stream waiting under the host lock would block stop. Missing cgroups must be reported before expiry."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    first = threading.Event()
    release = threading.Event()
    replies = []

    class Stream(io.BytesIO):
        def flush(self):
            replies.append(json.loads(self.getvalue()))
            self.seek(0)
            self.truncate()
            if len(replies) == 1:
                first.set()
                assert release.wait(10)

    stream = Stream()
    thread = threading.Thread(target=hs.serve, args=(peer.host, '{"v":1,"verb":"follow"}', io.BytesIO(), stream),
                              daemon=True)
    thread.start()
    try:
        assert first.wait(5)
        assert replies == [{"live": {pl.unit_name(H, 1): None}}]
        assert peer.call("stop", h=H, linger=False)[0]["ok"]
    finally:
        release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert replies[1:] == [{"live": {}}, {"ok": True}]


def test_thirty_supervisors_share_one_session_and_take_over_on_cancel(tmp_path, monkeypatch) -> None:
    """Readers must see a complete snapshot even when the shared session publishes a concurrent update."""
    workers = [pl.run_hash(f"task-{i}", NONCE) for i in range(30)]
    requests = []
    connected = threading.Event()
    send = threading.Event()
    drop = threading.Event()
    takeover = threading.Event()

    def transport(argv, stdin, timeout, limit, cancel, *, on_line):
        requests.append(json.loads(argv[-1]))
        if len(requests) == 1:
            connected.set()
            assert send.wait(5)
        else:
            takeover.set()
        on_line(json.dumps({"live": {pl.unit_name(h, 1): None for h in workers}}).encode())
        if len(requests) == 1:
            assert drop.wait(10)
            on_line(json.dumps({"live": {pl.unit_name(h, 1): None for h in workers[:-1]}}).encode())
        assert cancel.wait(10)
        return None, b"", True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    watches = [_watch_client().watch_shared(workers[0], 1, tmp_path)]
    try:
        assert connected.wait(5)
        watches.extend(_watch_client().watch_shared(h, 1, tmp_path) for h in workers[1:])
        send.set()
        wait_until(lambda: all(w.observation is not None for w in watches), timeout=5)
        assert requests == [{"v": 1, "verb": "follow"}]
        snapshot = next(path for path in tmp_path.glob(".follow-*") if path.read_bytes().startswith(b"{"))
        with snapshot.open("rb") as reader:
            drop.set()
            assert watches[-1].wake.wait(5)
            assert pl.unit_name(workers[-1], 1) in json.load(reader)["live"]
        assert not any(w.wake.is_set() for w in watches[:-1])
        watches[0].cancel.set()
        assert takeover.wait(5)
        assert len(requests) == 2
    finally:
        drop.set()
        for watch in watches:
            watch.cancel.set()


def test_old_peer_keeps_early_exit_watch(tmp_path, monkeypatch) -> None:
    """An old peer must still deliver immediate exit hints while regular checks continue."""
    requests = []

    def transport(argv, stdin, timeout, limit, cancel, *, on_line=None):
        requests.append(json.loads(argv[-1]))
        if on_line:
            on_line(b'{"code":"verb_unknown","ok":false}')
        return 0, b'{"ok":true,"changed":true}\n', True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    watch = _watch_client().watch_shared(H, 1, tmp_path)
    assert watch.wake.wait(3) and watch.observation is None
    assert requests == [{"v": 1, "verb": "follow"}, {"v": 1, "verb": "watch", "h": H, "n": 1}]


@pytest.mark.parametrize("event", ["exit", "cancel", "lost", "missing", "early_absence"])
def test_shared_liveness_never_replaces_terminal_check(tmp_path, monkeypatch, event) -> None:
    """A missing unit needs confirmation. A stale absence must allow a retry without immediate reconnects."""
    from tests.dispatcher.test_placement_faults import FakeClock

    clock = FakeClock()
    settings = pl.PlacementSettings(enabled=True, import_free_floor_bytes=1)
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(), linger=True))
    child = world.run.start(1, "inputs")
    assert child is not None
    watch = pl.LaunchWatch(fresh_for_s=6)
    monkeypatch.setattr(world.hands, "watch_shared", lambda h, n, directory: watch, raising=False)

    def tick():
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0)

    tick()
    samples = []
    child.on_output_sample = lambda *row: samples.append(row)
    clock.t += settings.retry_interval_s
    times = ("2026-12-28T02:10:00+00:00", "2026-12-28T02:25:00+00:00")
    watch.observation = (clock.t, times)
    tick()
    assert samples == [(1, *times)]
    assert world.hands.count("check") == 1 and not world.hands.count("get")
    if event == "early_absence":
        replacement = pl.LaunchWatch()
        monkeypatch.setattr(world.hands, "watch_shared", lambda *args: replacement)
        watch.cancel.set()
        watch.wake.set()
        tick()
        assert child._watch is not replacement and world.hands.count("check") == 2
        clock.t += settings.retry_interval_s
        tick()
        assert child._watch is replacement
        return
    if event == "cancel":
        assert world.run.cancel("request") == "cancel_marked"
        assert child.wait(timeout=0) == -15 and not world.hands.count("get")
    elif event == "exit":
        world.hands.stop(world.h, linger=True)
        watch.wake.set()
        assert child.wait(timeout=0) == 0
        assert world.run.commit(world.final) == "done" and world.final.read_bytes() == outputs()["final"]
    elif event == "missing":
        world.hands.runs[world.h].units.clear()
        clock.t += settings.retry_interval_s
        with pytest.raises(pl.PlacementImportRefused, match="launch_missing"):
            child.wait(timeout=0)
    else:
        world.hands.reachable = False
        clock.t += settings.retry_interval_s
        tick()
        clock.t += settings.unreachable_grace_s + 1
        watch.observation = (clock.t, None)
        with pytest.raises(pl.PlacementError, match="placement_unreachable"):
            child.wait(timeout=0)
    assert watch.cancel.is_set() and world.hands.count("check") <= 2


def test_stalled_stream_kills_the_process_even_after_a_live_frame(tmp_path, monkeypatch) -> None:
    """A silent forced command can outlive SSH keepalives. Bound even an authenticated, half-finished stream."""
    script = tmp_path / "fake"
    script.write_text(f"#!{sys.executable}\nimport signal\nprint('live', flush=True)\nsignal.pause()\n")
    script.chmod(0o700)
    lines = []
    elapsed = 0

    def now():
        nonlocal elapsed
        if lines:
            elapsed += 1
        return elapsed

    monkeypatch.setattr(hands_ssh, "time", SimpleNamespace(monotonic=now))
    result = hands_ssh._run([str(script)], b"", 60, 1024, threading.Event(), on_line=lines.append)
    assert lines == [b"live"] and result[0] is None and elapsed < 60


def test_follow_renews_on_expiry_and_discards_liveness_on_a_broken_stream(tmp_path, monkeypatch) -> None:
    """A cut replacement must allow a later retry without deferring or immediately waking a check."""
    calls = []

    def transport(argv, stdin, timeout, limit, cancel, *, on_line):
        calls.append(json.loads(argv[-1])["verb"])
        frame = json.dumps({"live": {pl.unit_name(H, 1): None}}).encode()
        on_line(frame)
        if len(calls) == 1:
            on_line(b'{"ok":true}')
            return 0, frame + b'\n{"ok":true}\n', True
        return 0, frame + b'\n{"ok":', True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    watch = _watch_client().watch_shared(H, 1, tmp_path)
    assert watch.expired.wait(3) and not watch.wake.is_set()
    assert watch.observation is None and calls == ["follow", "follow"]


def test_follow_picks_up_a_new_launch_before_the_next_heartbeat(peer, monkeypatch) -> None:
    """A short launch that starts during a shared watch must get the same exit detection as earlier launches."""
    first = "e" * 24
    launch = peer.host.launch_dir(first, 1)
    launch.mkdir(parents=True)
    (peer.cgroups / first).mkdir()
    (launch / "gate.json").write_text(json.dumps({"gate": "passed", "cgroup": "/" + first}))
    stream = io.BytesIO()
    waits = []

    def next_scan(delay):
        waits.append(delay)
        if len(waits) == 1:
            assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
        else:
            raise StopIteration

    monkeypatch.setattr(hs, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: 0.0, "sleep": next_scan}))
    with pytest.raises(StopIteration):
        peer.host.follow(stream)
    frames = [json.loads(line)["live"] for line in stream.getvalue().splitlines()]
    assert frames[0] == {pl.unit_name(first, 1): None}
    assert len(frames) == 2 and pl.unit_name(H, 1) in frames[1]


def test_follow_keeps_output_times_and_never_alerts_on_a_collected_unit(peer, tmp_path, monkeypatch) -> None:
    """Even during a long prepare, report activity with silence evidence only while the unit is active."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    directory = peer.host.launch_dir(H, 1) / "out" / ".task"
    directory.mkdir()
    at, checked = "2026-12-28T02:10:00+00:00", "2026-12-28T02:25:00+00:00"
    record = dict(task_id=TASK, run_nonce=NONCE, status="running", last_output_at=at,
                  silent_checked_at=checked, private="do not forward")
    (directory / "task.json").write_text(json.dumps(record))
    frames = []
    active = [True]

    class Stream(io.BytesIO):
        def flush(self):
            frames.append(json.loads(self.getvalue()))
            self.seek(0)
            self.truncate()
            if len(frames) == 2:
                raise StopIteration
            active.clear()

    monkeypatch.setattr(peer.host, "unit_active", lambda unit: bool(active))

    def sleep(delay):
        assert frames, "follow blocked on the host lock"
        clock.now += delay

    clock = SimpleNamespace(now=0.0, monotonic=lambda: clock.now, sleep=sleep)
    monkeypatch.setattr(hs, "time", clock)
    with peer.host.locked(), pytest.raises(StopIteration):
        peer.host.follow(Stream())
    unit = pl.unit_name(H, 1)
    assert frames == [{"live": {unit: [at, checked]}}, {"live": {unit: [at, None]}}]

    def transport(argv, stdin, timeout, limit, cancel, *, on_line):
        on_line(json.dumps(frames[0]).encode())
        assert cancel.wait(10)
        return None, b"", True

    monkeypatch.setattr(hands_ssh, "_run", transport)
    watch = _watch_client().watch_shared(H, 1, tmp_path)
    try:
        wait_until(lambda: watch.observation is not None, timeout=5)
        assert watch.observation[1] == (at, checked)
    finally:
        watch.cancel.set()
