"""Private fleet registration and worktree boundaries, with fictional projects only."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from lu_machinery import host_context
from lu_machinery.api.config import monitor_projects
from lu_machinery.common import git_credentials
from lu_machinery.config_layer import loader
from lu_machinery.dispatcher import agy_sandbox, git, write_boundary
from lu_machinery.dispatcher.placement import run_hash
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.opsec import git_push
from lu_machinery.opsec import prepublish as gate
from lu_machinery.orchestration import fleet_repos as fleet
from lu_machinery.orchestration.merge_queue_keeper import GitHub
from tests.dispatcher.conftest import run_git
from tests.dispatcher.test_agy_sandbox_host_binding import _bwrap_usable
from tests.dispatcher.test_real_run import World
from tests.host_context.conftest import build_host_layout
from tests.opsec_fixtures import make_tooling
from tests.opsec_fixtures import synthetic_opsec as synthetic_opsec

PUBLIC = {"github": "example/demo", "local_name": "demo", "role": "public-project",
          "default": True, "repository_id": 321, "visibility": "public", "alternate_github": "example/older"}
PRIVATE = {"github": "example/moonfern", "local_name": "fern-tree", "role": "private-project",
           "visibility": "private", "withheld_paths": ["records/raw"], "verdict_recorder": True}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    folder = tmp_path / "settings"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("LU_CONFIG_DIR", str(folder))
    base = tmp_path / "fleet_repos.yaml"
    base.write_text(yaml.safe_dump({"repos": {"demo": PUBLIC}}))
    monkeypatch.setattr(fleet, "_CONFIG_PATH", base)
    monkeypatch.setattr(git, "_fleet_repos_path", lambda: base)
    monkeypatch.setattr(gate, "_catalog_path", lambda: base)
    monkeypatch.setattr(gate, "_PACKAGED_CATALOG_PATH", base)
    fleet.clear_repository_cache()
    yield folder / ".fleet_repos.private.yaml"
    fleet.clear_repository_cache()


def test_host_additions_share_cached_routing_and_cannot_expose_monitor_identities(registry):
    assert set(fleet.load_fleet_repos()) == {"demo"}
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    assert set(fleet.load_fleet_repos()) == {"demo"}
    fleet.clear_repository_cache()
    assert git.repository_key("example/moonfern") == "fernkey"
    row = fleet.registered_repo("fernkey")
    assert row.authorized_visibility == "private" and row.withheld_paths == ("records/raw",)
    assert gate.catalog()["fernkey"]["verdict_recorder"]
    projects = monitor_projects()
    assert projects.reason is None
    assert projects.repository_rows([{"key": row.key, "repository": row.github, "private": True}], "journal") == []
    with pytest.raises(fleet.FleetRepoError) as error:
        fleet.canonical_repo_key("unknown")
    assert row.key not in str(error.value)
    registry.unlink()
    assert fleet.registered_repo("fernkey") == row
    fleet.clear_repository_cache()
    assert set(fleet.load_fleet_repos()) == {"demo"}


@pytest.mark.parametrize(("key", "changes"), [
    ("demo", {}), ("DEMO", {}), ("fernkey", {"local_name": "Demo"}),
    ("fernkey", {"github": "example/OLDER"}), ("fernkey", {"repository_id": 321}),
    ("fernkey", {"role": "public-project", "visibility": "public"}), ("fernkey", {"default": True}),
    ("fernkey", {"local_name": "../other"}), ("fernkey", {"security_alerts": "yes"}),
    ("fernkey", {"trackers": {"example": False}}),
    ("fernkey", {"withheld_path": ["records"]}), ("fernkey", {"verdict_recorder": "false"}),
    ("fernkey", {"monitor": {"visible": True}}), ("fernkey", {"transport": "file"}),
    ("fernkey", {"alternate_github": "example/previous.git", "repository_id": 456}),
])
def test_host_cannot_shadow_or_bypass_row_validation_or_disclose_the_bad_name(registry, key, changes):
    registry.write_text(yaml.safe_dump({"repos": {key: {**PRIVATE, **changes}}}))
    with pytest.raises(fleet.FleetRepoError, match="private registry") as error:
        fleet.load_fleet_repos()
    assert "fernkey" not in str(error.value) and "moonfern" not in str(error.value)


def test_duplicate_yaml_keys_and_symlinks_are_not_absent_files(registry):
    registry.write_text("repos:\n  fernkey: {}\n  fernkey: {}\n")
    with pytest.raises(ValueError, match="duplicate"):
        git.repository_key("example/moonfern")
    target = registry.rename(registry.with_suffix(".other"))
    registry.symlink_to(target)
    with pytest.raises(ValueError, match="private registry"):
        git.repository_key("example/moonfern")


@pytest.mark.parametrize("paths", ["raw", ["/raw"], ["data/../raw"], ["data/*"], ["raw\n!/*"], [None]])
def test_nonliteral_sparse_rules_cannot_be_registered(paths):
    with pytest.raises(ValueError, match="withheld_paths"):
        git_credentials.validated_repository_rows({"demo": {**PUBLIC, "withheld_paths": paths}})


@pytest.mark.parametrize("name", ["FERNKEY", "example/Moonfern.git", "fern-tree"])
def test_public_ticket_or_notice_cannot_name_a_host_project(registry, synthetic_opsec, name):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    gate.check_texts("example/demo", ["Unrelated work"])
    with pytest.raises(gate.PublishBlocked) as error:
        gate.check_texts("example/demo", ["Headline", f"See {name} for details", name])
    assert error.value.indices == {1, 2}
    assert name not in str(error.value)


def test_private_name_in_squash_body_is_a_blocking_finding_not_scanner_downtime(registry, monkeypatch):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    github = GitHub(registry.parent, "example/demo")
    pull = {"headRefOid": "tip", "viewerMergeHeadlineText": "Title", "viewerMergeBodyText": "See fernkey"}
    monkeypatch.setattr(github, "json", lambda _: {"data": {"repository": {"pullRequest": pull}}})
    assert github.squash_blocked(1, "tip") is True


def test_runtime_override_projection_never_copies_private_registry_to_workers(registry):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    (registry.parent / "settings.yaml").write_bytes(b"{}")
    _, files = agy_sandbox._validated_override_files({"LU_CONFIG_DIR": str(registry.parent)})
    assert files == (("settings.yaml", b"{}"),)


def test_bound_writer_receives_installed_withholding_rules_in_readonly_projection(registry, monkeypatch):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    monkeypatch.setattr(loader, "resolve_override_dir", lambda **kw: (registry.parent, True))
    argv, descriptors, _ = agy_sandbox._plan_host_projections({"LU_CONFIG_DIR": str(registry.parent)})
    try:
        mounts = {argv[i + 2]: int(argv[i + 1]) for i, op in enumerate(argv) if op == "--ro-bind-data"}
        assert str(registry) in mounts
        data = yaml.safe_load(os.read(mounts[str(registry)], 4096))
        assert data["repos"]["fernkey"]["withheld_paths"] == ["records/raw"]
    finally:
        for fd in descriptors:
            os.close(fd)


def test_bound_writer_cannot_promote_an_override_to_installed_registry(registry, monkeypatch):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    monkeypatch.setattr(host_context, "DEFAULT_PATH", registry.parent.parent / "absent")
    monkeypatch.setattr(loader, "_default_config_dir", lambda: registry.parent.parent / "unconfigured")
    with pytest.raises(agy_sandbox.Refused, match="config_override_unprojectable"):
        agy_sandbox._plan_host_projections({"LU_CONFIG_DIR": str(registry.parent)})


def test_bound_worker_cannot_write_projected_private_registry(registry, monkeypatch):
    if not _bwrap_usable():
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("the worker registry boundary needs bubblewrap on CI")
        pytest.skip("requires a working bubblewrap namespace")
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    monkeypatch.setattr(loader, "resolve_override_dir", lambda **kw: (registry.parent, True))
    argv, descriptors, _ = agy_sandbox._plan_host_projections({"LU_CONFIG_DIR": str(registry.parent)})
    probe = """
import errno, os, sys
with open(sys.argv[1]) as stream:
    assert 'fernkey' in stream.read()
try:
    os.close(os.open(sys.argv[1], os.O_WRONLY))
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES)
else:
    raise SystemExit('registry writable')
assert os.statvfs(sys.argv[1]).f_flag & os.ST_RDONLY
"""
    try:
        subprocess.run(["bwrap", "--ro-bind", "/", "/", "--proc", "/proc", "--unshare-pid", *argv,
                        "--", sys.executable, "-I", "-c", probe, str(registry)],
                       pass_fds=descriptors, timeout=30, check=True)
    finally:
        for fd in descriptors:
            os.close(fd)


def test_placed_agy_commit_preserves_the_projected_registry_across_hook_reentry(tmp_path):
    """The commit scanner must see the installed projection even after the hook pins its own runtime."""
    if not _bwrap_usable():
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail("the worker registry boundary needs bubblewrap on CI")
        pytest.skip("requires a working bubblewrap namespace")

    root = Path(__file__).resolve().parents[2]
    layout = build_host_layout(tmp_path)
    repo = Path(layout.data["repos"]["machinery"])
    config = tmp_path / "settings"
    config.mkdir()
    registry = config / ".fleet_repos.private.yaml"
    entry = tmp_path / "current"
    entry.symlink_to(layout.python.parents[1], target_is_directory=True)
    layout.data["runtime"]["python"] = str(entry / "bin/python")
    layout.data["config_dir"] = str(config)
    layout.write()
    tools = yaml.safe_load(host_context.REGISTRY_PATH.read_text())["repos"]["infra-private"]["local_name"]
    make_tooling(repo.parent / tools / "tools/public_opsec_scan")
    shutil.copytree(root / ".githooks", repo / ".githooks", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(root / ".pre-commit-config.yaml", repo)
    run_git(repo, "config", "user.email", "fixture@example.invalid")
    run_git(repo, "config", "user.name", "Fixture")
    run_git(repo, "add", ".pre-commit-config.yaml", ".githooks")
    run_git(repo, "commit", "-qm", "base")
    base = run_git(repo, "rev-parse", "HEAD")
    env = dict(layout.env, PATH=f"{tmp_path}:{os.defpath}", HOME=str(tmp_path), TMPDIR=str(tmp_path),
               LU_PYTHON=layout.data["runtime"]["python"], LU_TASK_SCRATCH=str(tmp_path),
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    installer = Path(host_context.__file__).with_name("install_git_hooks.sh")
    subprocess.run(["bash", installer], cwd=repo, env=env, check=True, timeout=30)

    # Answer only the fixture's ownership query locally. Use the actual placed-worker scope reader.
    nonce = "a" * 32
    scope = peer_relay._scope(dict(task_id="fixture", run_nonce=nonce, agent="agy", mode="workspace-write",
                                   owned_paths=["note"], worktree_base_sha=base, worktree_start_sha=base))
    relay = tmp_path / "ssh"
    relay.write_text("#!/bin/sh\ncat <<'EOF'\n" + json.dumps({"scope": scope}) + "\nEOF\n")
    relay.chmod(0o700)
    env.update(LEARN_UKRAINIAN_DISPATCH_TASK_ID="fixture", LEARN_UKRAINIAN_DISPATCH_AGENT="agy",
               LU_PLACED_WORKTREE=str(repo), LU_PLACED_LAUNCH=f"fixture:{run_hash('fixture', nonce)}:1",
               LU_FLEET_COMMS_RELAY="fixture")
    host_context.project_worker_hook_context(env)
    assert "LU_CODEX_HOOK_CONTEXT" in env
    # Pytest isolates DEFAULT_PATH in this process. Mount over the actual hook subprocess's default.
    default = subprocess.check_output(
        [layout.python, "-I", "-c", "from lu_machinery.host_context import DEFAULT_PATH; print(DEFAULT_PATH)"],
        env=env, text=True, timeout=30,
    ).strip()
    env.update(LU_HOST_CONTEXT=default, LU_CONFIG_DIR=str(config))

    def commit(message):
        (repo / "note").write_text(message)
        run_git(repo, "add", "note")
        cmd = ["bwrap", "--unshare-user", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
               "--unshare-pid", "--bind", str(tmp_path), str(tmp_path),
               # A clean runner has no mount point for the binding under the read-only root.
               "--tmpfs", "/etc", "--ro-bind", str(layout.file), default, "--remount-ro", "/etc",
               "--ro-bind", str(config), str(config),
               "--", "git", "commit", "-qm", message]
        return subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, timeout=30, check=False)

    registry.write_text("repos: [")
    damaged = commit("damaged")
    assert damaged.returncode != 0 and "invalid_registry" in damaged.stderr
    assert run_git(repo, "rev-parse", "HEAD") == base
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    present = commit("present")
    assert present.returncode == 0, present.stderr
    assert run_git(repo, "show", "HEAD:note") == "present"
    assert commit("fernkey").returncode != 0
    assert run_git(repo, "show", "HEAD:note") == "present"
    registry.unlink()
    absent = commit("absent")
    assert absent.returncode == 0, absent.stderr
    assert run_git(repo, "show", "HEAD:note") == "absent"


def test_hook_origin_cannot_grant_installed_trust_without_both_projections(registry, monkeypatch):
    """Only a checked hook snapshot of the read-only default can recover installed rows."""
    layout = build_host_layout(registry.parent.parent)
    pointer = layout.file.parent / "current"
    pointer.symlink_to(layout.python.parents[1])
    entry = pointer / "bin/python"
    layout.data["runtime"]["python"] = str(entry)
    layout.data["config_dir"] = str(registry.parent)
    layout.write()
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    monkeypatch.setattr(host_context, "DEFAULT_PATH", layout.file)
    worker = dict(layout.env, LEARN_UKRAINIAN_DISPATCH_TASK_ID="fixture", LEARN_UKRAINIAN_DISPATCH_AGENT="agy",
                  LU_TASK_SCRATCH=str(layout.file.parent))
    host_context.project_worker_hook_context(worker)
    monkeypatch.setattr(os, "environ", worker)
    monkeypatch.setattr(sys, "executable", str(entry))
    hook = host_context.worker_hook_environment()
    hook["LU_CONFIG_DIR"] = str(layout.file.parent)
    monkeypatch.setattr(os, "environ", hook)
    readonly = {layout.file, registry.parent, registry}
    monkeypatch.setattr(os, "statvfs", lambda p: SimpleNamespace(f_flag=os.ST_RDONLY if p in readonly else 0))
    assert gate.is_private(PRIVATE["github"])
    with pytest.raises(write_boundary.Refused, match="unvalidated_projection"):
        write_boundary._config_override_projection(hook)

    for name in ("LU_CODEX_HOOK_CONTEXT", "LU_CODEX_HOOK_CONTEXT_SHA256", "LU_WORKER_HOOK_ORIGINAL_CONTEXT",
                 "LEARN_UKRAINIAN_DISPATCH_TASK_ID"):
        with monkeypatch.context() as patch:
            patch.delenv(name)
            with pytest.raises(gate.PublishBlocked):
                gate.is_private(PRIVATE["github"])
    readonly.remove(layout.file)
    with pytest.raises(gate.PublishBlocked):
        gate.is_private(PRIVATE["github"])
    readonly.add(layout.file)
    snapshot = Path(hook["LU_HOST_CONTEXT"])
    snapshot.write_text(json.dumps({**json.loads(snapshot.read_bytes()), "config_dir": str(layout.file.parent)}))
    hook["LU_CODEX_HOOK_CONTEXT_SHA256"] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    with pytest.raises(gate.PublishBlocked):
        gate.is_private(PRIVATE["github"])


@pytest.mark.parametrize("readonly", [True, False])
def test_projected_binding_trusts_only_its_readonly_registry(registry, monkeypatch, readonly):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    source = registry.parent.parent / "host.v1.json"
    source.write_text(json.dumps({"schema": host_context.SCHEMA, "config_dir": str(registry.parent)}))
    monkeypatch.setattr(host_context, "DEFAULT_PATH", source)
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(source))
    monkeypatch.setenv("LU_CONFIG_DIR", str(source.parent))
    monkeypatch.setattr(os, "statvfs", lambda p: SimpleNamespace(f_flag=os.ST_RDONLY if readonly or p == source else 0))
    if readonly:
        assert gate._packaged_catalog()["fernkey"]["withheld_paths"] == ["records/raw"]
    else:
        with pytest.raises(gate.PublishBlocked):
            gate._packaged_catalog()


@pytest.mark.parametrize("binding", [True, False])
def test_readonly_projected_settings_without_registry_keep_publication_available(tmp_path, monkeypatch, binding):
    source = tmp_path / "host.v1.json"
    config = tmp_path / "config"
    config.mkdir(mode=0o755)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", source)
    monkeypatch.setenv("LU_CONFIG_DIR", str(config))
    if binding:
        source.write_text(json.dumps({"schema": host_context.SCHEMA, "config_dir": str(config)}))
        monkeypatch.setenv(host_context.CONTEXT_ENV, str(source))
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    assert gate._packaged_catalog()


@pytest.mark.parametrize("kind", ["missing", "writable", "symlink"])
def test_absent_file_cannot_mask_unavailable_or_untrusted_config_directory(registry, kind):
    directory = registry.parent
    if kind == "writable":
        directory.chmod(0o777)
    else:
        directory.rmdir()
        if kind == "symlink":
            directory.symlink_to(directory.parent)
    with pytest.raises(fleet.FleetRepoError, match="private registry"):
        fleet.load_fleet_repos()
    with pytest.raises(gate.PublishBlocked):
        gate.catalog()


def test_public_monitor_label_cannot_disclose_a_private_project(registry):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    project = {"key": "de", "name": "Demo and Moonfern", "accent": "#112233", "sources": ["journal"]}
    fleet.default_config_path().write_text(yaml.safe_dump({"repos": {"demo": {**PUBLIC, "monitor": project}}}))
    projects = monitor_projects()
    assert not projects.catalog()["projects"]
    assert "moonfern" not in str(projects.catalog()).lower()


@pytest.mark.parametrize("flags", [("--full-checkout",), ("--sparse-include", "curriculum")])
def test_full_checkout_still_withholds_nested_tree_before_provider_starts(tmp_path, flags):
    world = World(tmp_path)
    profile = tmp_path / "home/fleet_repos.yaml"
    data = yaml.safe_load(profile.read_text())
    data["repos"]["demo"]["withheld_paths"] = ["curriculum/raw"]
    profile.write_text(yaml.safe_dump(data))
    world.git(world.repo, "fetch", "origin")
    world.git(world.repo, "merge", "--ff-only", world.main)
    for directory in ("raw", "raw-copy"):
        path = world.repo / "curriculum" / directory
        path.mkdir(parents=True, exist_ok=True)
        (path / "item").write_text("fixture")
    world.git(world.repo, "add", "curriculum")
    world.git(world.repo, "commit", "-qm", "seed")
    world.git(world.origin, "fetch", str(world.repo), "main:refs/heads/main")
    provider = tmp_path / "bin/claude"
    provider.write_text(provider.read_text().replace(
        '"delivered\\n"', '",".join(sorted(p.name for p in pathlib.Path("curriculum").glob("raw*")))',
    ))
    ordered = world.dispatch("sparse", "--mode", "workspace-write", *flags)
    assert ordered.returncode == 0, ordered.stderr
    task, nonce = ordered.stdout.splitlines()
    result = world.python("-m", "lu_machinery.dispatch", "wait", task, "--run-nonce", nonce, "--timeout", "45")
    assert result.returncode == 0, result.stdout + result.stderr
    assert world.git(world.origin, "show", "claude/sparse:delivered.txt") == "raw-copy"


@pytest.mark.parametrize("new_branch", [True, False])
def test_push_refuses_even_reverted_withheld_changes_before_private_exemption(
    tmp_path, registry, monkeypatch, new_branch,
):
    registry.write_text(yaml.safe_dump({"repos": {"fernkey": PRIVATE}}))
    monkeypatch.setattr(gate, "is_private", lambda _dest: True)
    monkeypatch.setattr(git_push, "trusted_route", lambda *_args: True)
    root = tmp_path / "fern-tree"
    root.mkdir()
    run_git(root, "init", "-b", "main")
    run_git(root, "config", "user.name", "Fixture")
    run_git(root, "config", "user.email", "fixture@example.invalid")
    run_git(root, "commit", "--allow-empty", "-m", "base")
    base = run_git(root, "rev-parse", "HEAD")
    def default_branch(self, operation):
        assert operation == "default-head"
        repository = {"nameWithOwner": PRIVATE["github"], "defaultBranchRef": {"name": "trunk", "target": {"oid": base}}}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"repository": repository}}))

    monkeypatch.setattr(git_push.CanonicalPublicRepository, "_read", default_branch)
    monkeypatch.chdir(root)

    def push():
        tip = run_git(root, "rev-parse", "HEAD")
        line = f"HEAD {tip} refs/heads/change {'0' * len(base) if new_branch else base}\n"
        env = dict(os.environ)
        if new_branch:
            env["GIT_LITERAL_PATHSPECS"] = "1"
        git_push.scan_push(["origin", "https://github.com/example/moonfern.git"], line.encode(), env)

    for directory in ("raw-copy", "raw"):
        path = root / "records" / directory
        path.mkdir(parents=True, exist_ok=True)
        (path / "item").write_text("fixture")
        run_git(root, "add", "records")
        run_git(root, "commit", "-m", "change")
        if directory == "raw-copy":
            push()
    run_git(root, "revert", "--no-edit", "HEAD")
    with pytest.raises(gate.PublishBlocked, match="withheld"):
        push()
