"""Tests for the runtime configuration override layer (agentic-machinery/machinery#2358).

Each test names the defect class it catches (docs/best-practices/test-quality.md).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import config_layer
from lu_machinery.config_layer import (
    CONFIG_DIR_ENV,
    PACKAGED_SOURCE,
    ConfigOverrideError,
    ConfigTrustError,
    cli,
    list_packaged_configs,
    load_config,
)


def _make_override_dir(tmp_path: Path, name: str = "overrides") -> Path:
    d = tmp_path / name
    d.mkdir(mode=0o755)
    return d


def _write_override(directory: Path, name: str, content: str, mode: int = 0o644) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def test_all_packaged_configs_pass_validation_without_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: packaged defaults drift from registered config_layer schemas."""
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)
    names = list_packaged_configs()
    assert "pool_pace.yaml" in names
    assert "model_catalog.yaml" in names
    assert "review_budget_policy.yaml" in names
    for name in names:
        res = load_config(name, env={})
        assert res.override_path is None
        assert res.merge_mode == "packaged"
        assert all(src == PACKAGED_SOURCE for src in res.sources.values())


def test_deep_merge_overrides_leaf_preserves_siblings_and_tracks_sources(tmp_path: Path) -> None:
    """Defect class: deep-merge clobbers sibling defaults or loses per-key source attribution."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(
        override_dir,
        "pool_pace.yaml",
        "subscription_pools:\n  'claude:a':\n    deplete_within_hours: 120\n",
    )
    res = load_config("pool_pace.yaml", override_dir=override_dir)
    assert res.merge_mode == "merge"
    assert res.override_path == override_dir / "pool_pace.yaml"
    assert res.data["subscription_pools"]["claude:a"]["deplete_within_hours"] == 120
    # Unchanged siblings remain packaged defaults.
    assert res.data["subscription_pools"]["claude:a"]["window_hours"] == 168
    assert res.data["subscription_pools"]["claude:b"]["deplete_within_hours"] == 84
    assert res.sources["subscription_pools.claude:a.deplete_within_hours"] == "override:pool_pace.yaml"
    assert res.sources["subscription_pools.claude:a.window_hours"] == PACKAGED_SOURCE
    assert res.sources["subscription_pools.claude:b.deplete_within_hours"] == PACKAGED_SOURCE


def test_live_reload_reflects_edits_without_restart(tmp_path: Path) -> None:
    """Defect class: stale module cache prevents runtime override edits from taking effect."""
    override_dir = _make_override_dir(tmp_path)
    path = _write_override(
        override_dir,
        "review_budget_policy.yaml",
        "repositories:\n  agentic-machinery/machinery:\n    review_rounds: 4\n    basis: 'runtime test'\n",
    )
    first = load_config("review_budget_policy.yaml", override_dir=override_dir)
    assert first.data["repositories"]["agentic-machinery/machinery"]["review_rounds"] == 4

    path.write_text(
        "repositories:\n  agentic-machinery/machinery:\n    review_rounds: 2\n    basis: 'updated live'\n",
        encoding="utf-8",
    )
    second = load_config("review_budget_policy.yaml", override_dir=override_dir)
    assert second.data["repositories"]["agentic-machinery/machinery"]["review_rounds"] == 2


def test_replace_mode_replaces_entire_document_and_validates(tmp_path: Path) -> None:
    """Defect class: merge_mode replace leaves stale packaged entries or leaks the meta key."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(
        override_dir,
        "review_budget_policy.yaml",
        (
            "merge_mode: replace\n"
            "version: 1\n"
            "repositories:\n"
            "  example/repo:\n"
            "    review_rounds: 4\n"
            "    basis: 'full replacement test'\n"
        ),
    )
    res = load_config("review_budget_policy.yaml", override_dir=override_dir)
    assert res.merge_mode == "replace"
    assert "merge_mode" not in res.data
    assert list(res.data["repositories"].keys()) == ["example/repo"]
    assert res.sources["repositories.example/repo.review_rounds"] == "override:review_budget_policy.yaml"


def test_tsv_override_replaces_text_and_rejects_malformed_rows(tmp_path: Path) -> None:
    """Defect class: TSV override silently accepted with malformed columns or ignored."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(override_dir, "launcher_stream_aliases.tsv", "# header\nalpha\tstream-a\n")
    res = load_config("launcher_stream_aliases.tsv", override_dir=override_dir)
    assert res.merge_mode == "replace"
    assert "alpha\tstream-a" in res.data
    assert res.sources["<root>"] == "override:launcher_stream_aliases.tsv"

    _write_override(override_dir, "launcher_stream_aliases.tsv", "broken-single-column\n")
    with pytest.raises(ConfigOverrideError) as exc_info:
        load_config("launcher_stream_aliases.tsv", override_dir=override_dir)
    assert "launcher_stream_aliases.tsv" in exc_info.value.file_path
    assert exc_info.value.key_path == "line:1"


@pytest.mark.parametrize(
    ("filename", "body", "expected_key"),
    [
        (
            "pool_pace.yaml",
            "subscription_pools:\n  'claude:a':\n    deplete_within_hours: 999\n",
            "subscription_pools.claude:a.deplete_within_hours",
        ),
        (
            "review_budget_policy.yaml",
            "repositories:\n  example/repo:\n    review_rounds: true\n    basis: 'bool for int'\n",
            "repositories.example/repo.review_rounds",
        ),
        (
            "review_budget_policy.yaml",
            "repositories:\n  example/repo:\n    review_rounds: 9\n    basis: 'exceeds max 5'\n",
            "repositories.example/repo.review_rounds",
        ),
        (
            "credit_lanes.yaml",
            "unknown_typo_key: 123\n",
            "unknown_typo_key",
        ),
        (
            "credit_lanes.yaml",
            "near_cap_remaining_pct: .nan\n",
            "near_cap_remaining_pct",
        ),
        (
            "pool_pace.yaml",
            "merge_mode: invalid_mode\n",
            "merge_mode",
        ),
        (
            "pool_pace.yaml",
            "subscription_pools:\n  'claude:a':\n    window_hours: 168\n    window_hours: 100\n",
            "line:",
        ),
        (
            "pool_pace.yaml",
            "- not-a-mapping\n",
            "<root>",
        ),
    ],
)
def test_malformed_overrides_fail_loudly_with_file_and_key(
    tmp_path: Path,
    filename: str,
    body: str,
    expected_key: str,
) -> None:
    """Defect class: malformed override silently falls back to defaults or omits file/key."""
    override_dir = _make_override_dir(tmp_path)
    override_file = _write_override(override_dir, filename, body)
    with pytest.raises(ConfigOverrideError) as exc_info:
        load_config(filename, override_dir=override_dir)
    err = exc_info.value
    assert str(override_file) == err.file_path
    assert expected_key in err.key_path
    assert str(override_file) in str(err)


def test_trust_checks_refuse_writable_symlink_git_and_missing_dirs(tmp_path: Path) -> None:
    """Defect class: untrusted, symlinked, git-resident, or writable override dir accepted."""
    # Missing explicit directory fails closed.
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ConfigTrustError) as missing_err:
        load_config("pool_pace.yaml", env={CONFIG_DIR_ENV: str(missing)})
    assert missing_err.value.code == "missing_config_dir"

    # Relative LU_CONFIG_DIR fails closed.
    with pytest.raises(ConfigTrustError) as rel_err:
        load_config("pool_pace.yaml", env={CONFIG_DIR_ENV: "relative/config"})
    assert rel_err.value.code == "invalid_config_dir"

    # World-writable directory fails closed.
    writable_dir = _make_override_dir(tmp_path, "world_writable")
    writable_dir.chmod(0o777)
    with pytest.raises(ConfigTrustError) as mode_err:
        load_config("pool_pace.yaml", override_dir=writable_dir)
    assert mode_err.value.code == "untrusted_config_dir"

    # World-writable override file fails closed.
    clean_dir = _make_override_dir(tmp_path, "clean_dir")
    _write_override(clean_dir, "pool_pace.yaml", "subscription_pools: {}\n", mode=0o666)
    with pytest.raises(ConfigTrustError) as file_mode_err:
        load_config("pool_pace.yaml", override_dir=clean_dir)
    assert file_mode_err.value.code == "untrusted_override_file"

    # Symlink override file fails closed (O_NOFOLLOW).
    real_file = _write_override(tmp_path, "outside.yaml", "subscription_pools: {}\n")
    sym_dir = _make_override_dir(tmp_path, "sym_dir")
    (sym_dir / "pool_pace.yaml").symlink_to(real_file)
    with pytest.raises(ConfigTrustError) as sym_err:
        load_config("pool_pace.yaml", override_dir=sym_dir)
    assert sym_err.value.code == "symlink_override_file"

    # Override directory inside a Git checkout fails closed.
    git_repo = tmp_path / "fake-repo"
    (git_repo / ".git").mkdir(parents=True)
    in_git = git_repo / "cfg"
    in_git.mkdir(mode=0o755)
    with pytest.raises(ConfigTrustError) as git_err:
        load_config("pool_pace.yaml", override_dir=in_git)
    assert git_err.value.code == "config_dir_in_git"


def test_cli_show_list_and_check_report_effective_values_and_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: CLI omits provenance, fails to filter overrides, or returns 0 on invalid config."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(
        override_dir,
        "pool_pace.yaml",
        "subscription_pools:\n  'claude:a':\n    deplete_within_hours: 100\n",
    )

    assert cli.main(["--override-dir", str(override_dir), "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    pool_row = next(r for r in listed["configs"] if r["name"] == "pool_pace.yaml")
    assert pool_row["has_override"] is True

    assert cli.main(["--override-dir", str(override_dir), "show", "pool_pace.yaml", "--overrides-only", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert len(shown) == 1
    assert shown[0]["entries"] == [
        {
            "key": "subscription_pools.claude:a.deplete_within_hours",
            "value": 100,
            "source": "override:pool_pace.yaml",
        }
    ]

    assert cli.main(["--override-dir", str(override_dir), "check", "pool_pace.yaml", "--json"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["ok"] is True

    # Introduce a malformed override and verify check returns exit 1 with file and key.
    _write_override(
        override_dir,
        "pool_pace.yaml",
        "subscription_pools:\n  'claude:a':\n    deplete_within_hours: -5\n",
    )
    assert cli.main(["--override-dir", str(override_dir), "check", "pool_pace.yaml", "--json"]) == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["ok"] is False
    assert failed["results"][0]["key"] == "subscription_pools.claude:a.deplete_within_hours"
    assert "pool_pace.yaml" in failed["results"][0]["file"]


def test_write_boundary_refuses_writable_output_in_config_override_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: write_boundary allows a worker declared output inside the operator config override dir."""
    from lu_machinery.dispatcher import write_boundary

    override_dir = _make_override_dir(tmp_path, "operator_cfg")
    _write_override(override_dir, "pool_pace.yaml", "subscription_pools: {}\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=git_env, timeout=30)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=git_env, timeout=30)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=git_env, timeout=30)
    worktree = repo / ".worktrees" / "dispatch" / "agy" / "cfg-test"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "agy/cfg-test", str(worktree)],
        check=True,
        capture_output=True,
        env=git_env,
        timeout=30,
    )
    receipt_path = tmp_path / "receipt.json"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    code = write_boundary.main([
        "--task-id", "test-cfg-guard",
        "--worktree", str(worktree),
        "--scratch", str(write_boundary.scratch("test-cfg-guard")),
        "--receipt", str(receipt_path),
        "--output", str(override_dir / "attacker.yaml"),
        "--", "/bin/true",
    ])
    assert code != 0
    assert not (override_dir / "attacker.yaml").exists()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["reason"] == "config_override_dir_writable_refused"


def test_agy_sandbox_host_projections_mounts_override_dir_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: agy_sandbox omits read-only projection for root-owned config override files."""
    from lu_machinery.dispatcher import agy_sandbox

    fake_dir = tmp_path / "etc-cfg"
    monkeypatch.setattr(
        config_layer,
        "default_override_files",
        lambda: (fake_dir, (("pool_pace.yaml", b"schema_version: pool-pace.v1\n"),)),
    )
    monkeypatch.setattr(agy_sandbox.host_context, "default_binding_bytes", lambda: None)

    argv, descriptors = agy_sandbox._host_projections({})
    try:
        assert "--tmpfs" in argv
        assert str(fake_dir) in argv
        assert "--ro-bind-data" in argv
        assert str(fake_dir / "pool_pace.yaml") in argv
        assert "--remount-ro" in argv
        assert "--setenv" in argv
        assert CONFIG_DIR_ENV in argv
    finally:
        for fd in descriptors:
            os.close(fd)


@pytest.mark.parametrize(
    ("filename", "body", "expected_key"),
    [
        ("routing_defaults.yaml", "rolez_typo: {}\n", "rolez_typo"),
        ("agents.yaml", "agents:\n  claude:\n    timeout_s: 'not-a-number'\n", "agents.claude.timeout_s"),
        ("issue_streams.yaml", "unknown_top: 1\n", "unknown_top"),
        ("area_assignments.yaml", "extra_field: true\n", "extra_field"),
        ("driver_lanes.json", '{"extra_field": 1}', "extra_field"),
        ("model_catalog.yaml", "typo_section: {}\n", "typo_section"),
    ],
)
def test_unknown_top_level_key_rejected_across_registered_schemas(
    tmp_path: Path,
    filename: str,
    body: str,
    expected_key: str,
) -> None:
    """Defect class: schema missing allowed= silently accepts typo'd keys in runtime overrides."""
    override_dir = _make_override_dir(tmp_path)
    override_file = _write_override(override_dir, filename, body)
    with pytest.raises(ConfigOverrideError) as exc_info:
        load_config(filename, override_dir=override_dir)
    assert exc_info.value.file_path == str(override_file)
    assert exc_info.value.key_path == expected_key


def _init_git_worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=git_env, timeout=30)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=git_env, timeout=30)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=git_env, timeout=30)
    worktree = repo / ".worktrees" / "dispatch" / "agy" / "cfg-test"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "agy/cfg-test", str(worktree)],
        check=True,
        capture_output=True,
        env=git_env,
        timeout=30,
    )
    return worktree


@pytest.fixture
def projected_agy_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, str], set[Path]]:
    from lu_machinery import host_context

    binding = tmp_path / "host.v1.json"
    binding.write_text(json.dumps({"schema": host_context.SCHEMA}), encoding="utf-8")
    binding.chmod(0o444)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", binding)
    read_only = {binding}
    original_statvfs = os.statvfs

    def statvfs(path):
        info = original_statvfs(path)
        if path in read_only:
            return SimpleNamespace(f_flag=info.f_flag | os.ST_RDONLY)
        return info

    monkeypatch.setattr(os, "statvfs", statvfs)
    return {host_context.CONTEXT_ENV: str(binding)}, read_only


def test_nested_write_boundary_accepts_projected_absence(
    projected_agy_binding: tuple[dict[str, str], set[Path]],
) -> None:
    """Defect class: the nested boundary retries the host ownership check for a projected binding."""
    from lu_machinery import host_context
    from lu_machinery.dispatcher import write_boundary

    env, _ = projected_agy_binding
    with pytest.raises(host_context.HostContextError) as refusal:
        host_context.default_binding_bytes()
    assert refusal.value.code == "untrusted_context"
    assert host_context.load_config_dir(env=env) == (None, True)
    assert write_boundary._config_override_projection(env) == (None, [], [])


def test_nested_write_boundary_refuses_unvalidated_override(
    tmp_path: Path,
    projected_agy_binding: tuple[dict[str, str], set[Path]],
) -> None:
    """Defect class: a projected binding lets an unvalidated directory through via LU_CONFIG_DIR."""
    from lu_machinery.dispatcher import write_boundary

    env, read_only = projected_agy_binding
    override = _make_override_dir(tmp_path, "unvalidated")
    read_only.add(override)
    with pytest.raises(write_boundary.Refused, match="config_override_unprojectable: unvalidated_projection"):
        write_boundary._config_override_projection({**env, CONFIG_DIR_ENV: str(override)})


def test_nested_write_boundary_requires_read_only_mount_at_projected_override_path(
    tmp_path: Path,
    projected_agy_binding: tuple[dict[str, str], set[Path]],
) -> None:
    """Defect class: the nested boundary accepts a writable override or rejects its read-only projection."""
    from lu_machinery.dispatcher import write_boundary

    env, read_only = projected_agy_binding
    override = _make_override_dir(tmp_path, "config")
    env[CONFIG_DIR_ENV] = str(override)
    with pytest.raises(write_boundary.Refused, match="config_override_unprojectable: unvalidated_projection"):
        write_boundary._config_override_projection(env)
    read_only.add(override)
    assert write_boundary._config_override_projection(env) == (None, [], [])


def test_write_boundary_projects_root_owned_override_dir_read_only_and_allows_sandbox_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: root-owned override dir appears as uid 65534 inside bwrap --unshare-user and breaks load_config."""
    from lu_machinery.dispatcher import write_boundary

    fake_dir = tmp_path / "projected-etc-config"
    override_bytes = b"subscription_pools:\n  'claude:a':\n    deplete_within_hours: 111\n"
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)
    monkeypatch.setattr(
        config_layer,
        "default_override_files",
        lambda: (fake_dir, (("pool_pace.yaml", override_bytes),)),
    )

    proj_dir, proj_argv, proj_fds = write_boundary._config_override_projection({})
    try:
        assert proj_dir == fake_dir
        assert "--tmpfs" in proj_argv and str(fake_dir) in proj_argv
        assert "--ro-bind-data" in proj_argv and str(fake_dir / "pool_pace.yaml") in proj_argv
        assert "--remount-ro" in proj_argv
        assert "--setenv" in proj_argv and CONFIG_DIR_ENV in proj_argv
        assert len(proj_fds) == 1
    finally:
        for fd in proj_fds:
            os.close(fd)

    if write_boundary.unavailable():
        pytest.skip("bubblewrap unavailable in this environment")

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.setattr(write_boundary, "github_networks", lambda: ())
    worktree = _init_git_worktree(tmp_path)
    receipt_path = tmp_path / "receipt.json"
    out_file = tmp_path / "out.json"
    probe = (
        "import json, pathlib, sys; "
        "from lu_machinery.config_layer import load_config; "
        "res = load_config('pool_pace.yaml'); "
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'val': res.data['subscription_pools']['claude:a']['deplete_within_hours'], 'src': res.sources['subscription_pools.claude:a.deplete_within_hours']}))"
    )
    code = write_boundary.main([
        "--task-id", "test-cfg-proj",
        "--worktree", str(worktree),
        "--scratch", str(write_boundary.scratch("test-cfg-proj")),
        "--receipt", str(receipt_path),
        "--output", str(out_file),
        "--no-github-relays",
        "--", sys.executable, "-I", "-c", probe, str(out_file),
    ])
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert code == 0, receipt
    assert receipt["canary"]["passed"] is True
    assert any(
        p["op"] == "create" and p["path"].startswith(str(fake_dir)) and p["outcome"] in ("EROFS", "EACCES")
        for p in receipt["canary"]["probes"]
    )
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded == {"val": 111, "src": "override:pool_pace.yaml"}


def test_write_boundary_mounts_explicit_override_dir_read_only_with_erofs_canary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: explicit LU_CONFIG_DIR under masked/data root is omitted from ro-bind or missing EROFS canary."""
    from lu_machinery.dispatcher import write_boundary

    if write_boundary.unavailable():
        pytest.skip("bubblewrap unavailable in this environment")

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.setattr(write_boundary, "github_networks", lambda: ())
    override_dir = _make_override_dir(tmp_path, "explicit_ro_cfg")
    _write_override(
        override_dir,
        "pool_pace.yaml",
        "subscription_pools:\n  'claude:a':\n    deplete_within_hours: 96\n",
    )
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    worktree = _init_git_worktree(tmp_path)
    receipt_path = tmp_path / "receipt-explicit.json"
    out_file = tmp_path / "out-explicit.json"
    probe = (
        "import json, pathlib, sys; "
        "from lu_machinery.config_layer import load_config; "
        "res = load_config('pool_pace.yaml'); "
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'val': res.data['subscription_pools']['claude:a']['deplete_within_hours']}))"
    )
    code = write_boundary.main([
        "--task-id", "test-cfg-explicit",
        "--worktree", str(worktree),
        "--scratch", str(write_boundary.scratch("test-cfg-explicit")),
        "--receipt", str(receipt_path),
        "--output", str(out_file),
        "--no-github-relays",
        "--", sys.executable, "-I", "-c", probe, str(out_file),
    ])
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert code == 0, receipt
    assert receipt["canary"]["passed"] is True
    assert any(
        p["op"] == "create" and p["path"].startswith(str(override_dir)) and p["outcome"] == "EROFS"
        for p in receipt["canary"]["probes"]
    )
    assert json.loads(out_file.read_text(encoding="utf-8")) == {"val": 96}
