"""Tests for command-scope Git fsync durability across isolated writing paths."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from lu_machinery.agent_runtime import env_sanitize
from lu_machinery.dispatcher import git as dispatcher_git
from lu_machinery.dispatcher import hands_serve, shared_checkout, write_boundary
from lu_machinery.fleet import sibling_git
from lu_machinery.git_durability import (
    GIT_DURABILITY_CONFIG,
    apply_git_durability_env,
    git_durability_args,
    preserve_git_durability_env,
)
from lu_machinery.orchestration import execution_safe_git


def _init_repo(path: Path) -> Path:
    env = {
        "PATH": os.defpath,
        "HOME": str(path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@local.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@local.invalid",
    }
    subprocess.run(["git", "init", "--quiet", str(path)], env=env, check=True, capture_output=True, timeout=30)
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "file.txt"], env=env, check=True, capture_output=True, timeout=30)
    subprocess.run(
        ["git", "-C", str(path), "commit", "--quiet", "-m", "init"],
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _show_origin_config(repo: Path, env: dict[str, str], *, extra_args: tuple[str, ...] = ()) -> tuple[str, str]:
    fsync = subprocess.run(
        ["git", *extra_args, "-C", str(repo), "config", "--show-origin", "--get", "core.fsync"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    method = subprocess.run(
        ["git", *extra_args, "-C", str(repo), "config", "--show-origin", "--get", "core.fsyncMethod"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    return fsync, method


def _assert_command_durability(fsync_out: str, method_out: str, repo: Path) -> None:
    assert fsync_out == "command line:\tall"
    assert method_out == "command line:\tbatch"
    repo_config = (repo / ".git" / "config").read_text(encoding="utf-8").lower()
    assert "fsync" not in repo_config


def _plant_hostile_git_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    evil = tmp_path / "hostile.gitconfig"
    evil.write_text("[core]\n\tfsync = none\n\tfsyncMethod = fsync\n[evil]\n\tleaked = yes\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(evil))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(evil))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.fsync=none' 'core.fsyncMethod=fsync' 'evil.leaked=yes'")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsync")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "none")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "core.fsyncMethod")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "fsync")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", "evil.leaked")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "yes")


def test_shared_helper_idempotent_and_strips_hostile_overrides(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    env = {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_PARAMETERS": "'core.fsync=none'",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "core.fsync",
        "GIT_CONFIG_VALUE_1": "none",
        "GIT_CONFIG_KEY_9": "evil.stray",
        "GIT_CONFIG_VALUE_9": "1",
    }
    apply_git_durability_env(env)
    assert "GIT_CONFIG_PARAMETERS" not in env
    assert "GIT_CONFIG_KEY_9" not in env
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_0"] == ""
    assert env["GIT_CONFIG_COUNT"] == "3"
    snapshot = dict(env)
    # Applying twice produces identical entries without duplication.
    apply_git_durability_env(env)
    assert env == snapshot
    fsync, method = _show_origin_config(repo, env)
    _assert_command_durability(fsync, method, repo)

    # -c helper carries the exact same pair.
    args = git_durability_args()
    assert len(args) == 2 * len(GIT_DURABILITY_CONFIG)
    plain = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    fsync_c, method_c = _show_origin_config(repo, plain, extra_args=args)
    _assert_command_durability(fsync_c, method_c, repo)

    # preserve_git_durability_env leaves env untouched when system config is active.
    normal = {"PATH": os.defpath}
    preserve_git_durability_env(normal)
    assert normal == {"PATH": os.defpath}


@pytest.mark.parametrize("token", [None, "synthetic-test-token"])
def test_env_sanitize_build_agent_env_sets_durability_against_hostile_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    _plant_hostile_git_config(monkeypatch, tmp_path)
    if token:
        monkeypatch.setenv("LU_AGENT_GITHUB_TOKEN", token)
    else:
        monkeypatch.delenv("LU_AGENT_GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)

    env = env_sanitize.build_agent_env(provider="claude")
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    fsync, method = _show_origin_config(repo, env)
    _assert_command_durability(fsync, method, repo)
    assert "GIT_CONFIG_PARAMETERS" not in env
    assert all(
        env[f"GIT_CONFIG_KEY_{i}"] != "evil.leaked" for i in range(int(env["GIT_CONFIG_COUNT"]))
    )

    # Without hostile GIT_CONFIG_GLOBAL, neither GIT_CONFIG_SYSTEM nor
    # GIT_CONFIG_PARAMETERS / GIT_CONFIG_COUNT can inject any extra key.
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    env_clean_global = env_sanitize.build_agent_env(provider="claude")
    fsync2, method2 = _show_origin_config(repo, env_clean_global)
    _assert_command_durability(fsync2, method2, repo)
    leaked = subprocess.run(
        ["git", "-C", str(repo), "config", "--get", "evil.leaked"],
        env=env_clean_global,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert leaked.returncode == 1
    assert env_clean_global["GIT_CONFIG_NOSYSTEM"] == "1"


def test_env_sanitize_isolated_fallback_sets_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(env_sanitize.tempfile, "mkdtemp", lambda **_kw: (_ for _ in ()).throw(OSError("disk full")))
    env = env_sanitize._isolated_git_env(str(tmp_path), None)
    env["PATH"] = os.defpath
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    fsync, method = _show_origin_config(repo, env)
    _assert_command_durability(fsync, method, repo)


def test_execution_safe_git_sets_durability_against_hostile_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _plant_hostile_git_config(monkeypatch, tmp_path)

    fsync = execution_safe_git.run_git(
        ["config", "--show-origin", "--get", "core.fsync"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    method = execution_safe_git.run_git(
        ["config", "--show-origin", "--get", "core.fsyncMethod"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    _assert_command_durability(fsync, method, repo)

    leaked = execution_safe_git.run_git(
        ["config", "--get", "evil.leaked"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert leaked.returncode == 1
    env_only = execution_safe_git.safe_git_env()
    assert env_only["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env_only["GIT_CONFIG_GLOBAL"] == os.devnull
    # safe_git_env() stays free of injected GIT_CONFIG_COUNT so read-only
    # config auditors such as host_context._check_repo see only repository keys.
    assert "GIT_CONFIG_COUNT" not in env_only


def test_dispatcher_verification_git_and_isolated_git_set_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _plant_hostile_git_config(monkeypatch, tmp_path)

    fsync = dispatcher_git._verification_git(repo, "config", "--show-origin", "--get", "core.fsync")
    method = dispatcher_git._verification_git(repo, "config", "--show-origin", "--get", "core.fsyncMethod")
    _assert_command_durability(fsync, method, repo)

    # _git(isolate=True) survives sanitized_git_env(strip_config_injection=True)
    # when GIT_CONFIG_NOSYSTEM is inherited from an isolated caller.
    fsync_iso = dispatcher_git._git(repo, "config", "--show-origin", "--get", "core.fsync", isolate=True)
    method_iso = dispatcher_git._git(repo, "config", "--show-origin", "--get", "core.fsyncMethod", isolate=True)
    _assert_command_durability(fsync_iso, method_iso, repo)

    # shared_checkout._git_raw also preserves durability when system config is disabled.
    fsync_raw = shared_checkout._git_raw(
        ["-C", str(repo), "config", "--show-origin", "--get", "core.fsync"], timeout=15
    ).stdout.decode().strip()
    method_raw = shared_checkout._git_raw(
        ["-C", str(repo), "config", "--show-origin", "--get", "core.fsyncMethod"], timeout=15
    ).stdout.decode().strip()
    _assert_command_durability(fsync_raw, method_raw, repo)


def test_bundle_placed_work_idx_git_runs_with_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    start = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    _plant_hostile_git_config(monkeypatch, tmp_path)

    observed_envs: list[dict[str, str]] = []
    real_run = subprocess.run

    def spy(argv, *args, **kwargs):
        if isinstance(argv, list) and "hash-object" in argv:
            observed_envs.append(dict(kwargs["env"]))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(dispatcher_git.subprocess, "run", spy)
    bundle = tmp_path / "recovery.bundle"
    result = dispatcher_git.bundle_placed_work(repo, start, bundle, max_bytes=1024 * 1024)
    assert result["bundled"] is True
    assert observed_envs, "expected bundle_placed_work to invoke idx_git hash-object"
    fsync, method = _show_origin_config(repo, observed_envs[0])
    _assert_command_durability(fsync, method, repo)


def test_write_boundary_git_sets_durability_against_hostile_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _plant_hostile_git_config(monkeypatch, tmp_path)

    fsync = write_boundary._git(repo, "config", "--show-origin", "--get", "core.fsync").strip()
    method = write_boundary._git(repo, "config", "--show-origin", "--get", "core.fsyncMethod").strip()
    _assert_command_durability(fsync, method, repo)


def test_hands_serve_fetch_commits_sets_durability_against_hostile_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _plant_hostile_git_config(monkeypatch, tmp_path)

    observed_envs: list[dict[str, str]] = []
    real_popen = subprocess.Popen

    class FakeFetchProc:
        returncode = 0

        def __init__(self, argv, **kwargs):
            observed_envs.append(dict(kwargs["env"]))

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def communicate(self, timeout=None):
            return (b"", b"")

    def popen_spy(argv, *args, **kwargs):
        if isinstance(argv, list) and "fetch" in argv:
            return FakeFetchProc(argv, **kwargs)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(hands_serve.subprocess, "Popen", popen_spy)
    status = hands_serve._fetch_commits(repo, "https://github.com/example/repo.git", ["a" * 40], timeout=15)
    assert status == "fetched"
    assert observed_envs
    fsync, method = _show_origin_config(repo, observed_envs[0])
    _assert_command_durability(fsync, method, repo)


def test_sibling_git_sets_durability_for_local_and_nonlocal_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _plant_hostile_git_config(monkeypatch, tmp_path)

    with sibling_git.git_session() as git:
        # Local command path delegates through execution_safe_git.
        fsync_local = git.text(repo, "config", "--show-origin", "--get", "core.fsync")
        method_local = git.text(repo, "config", "--show-origin", "--get", "core.fsyncMethod")
        _assert_command_durability(fsync_local, method_local, repo)

        # Non-local command path (SSH fetch, merge --ff-only) and HTTPS fetch pass git.options.
        fsync_opt, method_opt = _show_origin_config(repo, git.env, extra_args=tuple(git.options))
        _assert_command_durability(fsync_opt, method_opt, repo)
