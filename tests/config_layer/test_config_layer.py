"""Tests for the runtime configuration override layer (agentic-machinery/machinery#2358).

Each test names the defect class it catches (docs/best-practices/test-quality.md).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import config_layer
from lu_machinery.common.repo_root import machinery_path, machinery_root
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
    assert res.data["subscription_pools"]["claude:b"]["window_hours"] == 168
    assert "deplete_within_hours" not in res.data["subscription_pools"]["claude:b"]
    assert res.sources["subscription_pools.claude:a.deplete_within_hours"] == "override:pool_pace.yaml"
    assert res.sources["subscription_pools.claude:a.window_hours"] == PACKAGED_SOURCE
    assert res.sources["subscription_pools.claude:b.window_hours"] == PACKAGED_SOURCE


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


def test_coordinator_reporting_areas_validate_and_reject_invalid_fields(tmp_path: Path) -> None:
    """Defect class: malformed streamless area config (bad slug, owner or resting flag) slips past config_layer."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(
        override_dir,
        "coordinator_reporting.yaml",
        "areas:\n  - id: sample-area\n    name: Sample area\n    answers_for: Sample scope\n"
        "    repository: machinery\n    ticket: 3584\n    owner: cto\n    resting: false\n",
    )
    loaded = load_config("coordinator_reporting.yaml", override_dir=override_dir)
    assert loaded.data["areas"][0]["id"] == "sample-area"
    for bad, field in (
        ("areas:\n  - id: Bad_Slug\n    name: X\n    answers_for: Y\n    repository: machinery\n    ticket: 1\n", "areas[0].id"),
        ("areas:\n  - id: x\n    name: X\n    answers_for: Y\n    repository: machinery\n    ticket: 1\n    owner: other\n", "areas[0].owner"),
        ("streams:\n  - epic: 7994\n    name: X\n    milestone: Y\n    resting: 'yes'\n", "streams[0].resting"),
    ):
        _write_override(override_dir, "coordinator_reporting.yaml", bad)
        with pytest.raises(ConfigOverrideError) as exc_info:
            load_config("coordinator_reporting.yaml", override_dir=override_dir)
        assert field in str(exc_info.value)


def test_tsv_override_replaces_text_and_rejects_malformed_rows(tmp_path: Path) -> None:
    """Defect class: TSV override silently accepted with malformed columns or ignored."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(override_dir, "launcher_stream_aliases.tsv", "# header\nalpha\tstream-a\tlane-a\n")
    res = load_config("launcher_stream_aliases.tsv", override_dir=override_dir)
    assert res.merge_mode == "replace"
    assert "alpha\tstream-a\tlane-a" in res.data
    assert res.sources["<root>"] == "override:launcher_stream_aliases.tsv"

    _write_override(override_dir, "launcher_stream_aliases.tsv", "alpha\tstream-a\n")
    with pytest.raises(ConfigOverrideError, match="line:1"):
        load_config("launcher_stream_aliases.tsv", override_dir=override_dir)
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


def _operating_readers():
    """Exercise the values consumed by each decision, including warm in-process caches."""
    from lu_machinery.agent_runtime import failover, target_admission
    from lu_machinery.api import config, lesson_acceptance, ops_router, provider_limits, state_router, subscriptions
    from lu_machinery.api.session_streams_router import _coordinator_roster, _expected_coordinators
    from lu_machinery.ci.stack_currency_report import load_pin_rows
    from lu_machinery.config_layer import packaged_config_path
    from lu_machinery.config_layer.agent_defaults import default_account_setting
    from lu_machinery.dispatcher import brief_gate
    from lu_machinery.fleet import credit_lane, ignored_task_output, prepaid_status, routing_policy
    from lu_machinery.fleet_comms import message_plane
    from lu_machinery.lib import context_profiles
    from lu_machinery.maintenance import task_log_retention
    from lu_machinery.ops import driver_lanes
    from lu_machinery.orchestration import (
        dispatch_admission,
        driver_agent_type,
        fleet_taxonomy,
        issue_stream_audit,
        launcher_aliases,
    )
    from lu_machinery.review import contract_canary, model_catalog
    from lu_machinery.security import advisory_watch
    from lu_machinery.session_streams import t3_code
    from lu_machinery.signals import registry as signals_registry
    from lu_machinery.telemetry import cost_report

    def cooldown() -> int | None:
        chain = failover.load_failover_chain("codex", effective_model="gpt-6.2-sol")
        return chain.cooldown_ttl_s if chain else None

    def reporting():
        roster = _coordinator_roster()
        assert roster is not None
        assert _expected_coordinators(roster)
        return roster["epic:7994"]["name"]

    return {
        "advisory_watch.yaml": lambda: advisory_watch.settings()["scan_every_minutes"],
        "admission_limits.json": lambda: dispatch_admission.config_defaults().max_live_write_workers,
        "agent_defaults.yaml": lambda: default_account_setting("claude")[0],
        "agent_fallback_substitutions.yaml": lambda: target_admission._load_fallbacks(
            packaged_config_path("agent_fallback_substitutions.yaml")
        )["claude"],
        "agent_runtime_failover.yaml": cooldown,
        "alert_owners.yaml": lambda: ops_router.alert_owner("TokenDataStale"),
        "brief_clauses.yaml": lambda: brief_gate.standard_clauses()["NO-TMUX"],
        "contract_canary_accounts.yaml": lambda: contract_canary.configured_canary_plan(
            {"claude": "model"}
        )["claude"][1]["--claude-account"],
        "coordinator_reporting.yaml": reporting,
        "model_catalog.yaml": lambda: model_catalog.load_model_catalog()["refresh_after_days"],
        "model_prices.yaml": lambda: (
            float(prepaid_status.load_model_prices().lookup("gpt-6.2-sol").input),  # type: ignore[union-attr]
            cost_report.load_cost_rates()["gpt-6.2-sol"]["input"],
        ),
        "monitor_schedule.yaml": lambda: lesson_acceptance.settings()["port"],
        "provider_limits.yaml": lambda: provider_limits.settings()["notice"]["enabled"],
        "routing_defaults.yaml": lambda: routing_policy.resolve_job("implement")["handoff"],
        "agent_budgets.yaml": lambda: (
            prepaid_status.load_prepaid_budgets()["deepseek"]["warm_usd"],
            state_router._load_agent_budgets()[0]["deepseek"]["warm_usd"],
            state_router._load_agent_budgets(packaged_config_path("agent_budgets.yaml"))[0]["deepseek"]["warm_usd"],
        ),
        "pool_pace.yaml": lambda: subscriptions.read_pace_config()["unspent_headroom"]["urgent_reset_hours"],
        "area_assignments.yaml": lambda: driver_agent_type.resolve_driver_agent_type("infra"),
        "context_profiles.yaml": lambda: context_profiles.get_profile("native_codex")["cold_start_budget_tokens"],
        "credit_lanes.yaml": lambda: credit_lane.load_policy().credit_max_age_s,
        "driver_lanes.json": lambda: driver_lanes.load_registry().settings["claude_handoff_pct"],
        "fleet_communications.yaml": message_plane._configured_default_plane_mode,
        "fleet_repos.yaml": lambda: config.monitor_projects().named["public"].name,
        "fleet_taxonomy.yaml": lambda: fleet_taxonomy.load_fleet_taxonomy().areas["infra"].aliases,
        "issue_streams.yaml": lambda: issue_stream_audit.load_registry().get("fixture"),
        "launcher_stream_aliases.tsv": lambda: launcher_aliases.load_launcher_aliases().get("fixture"),
        "signals.yaml": lambda: signals_registry.load_registry(check_imports=False, check_runbooks=False).global_mode,
        "stack_pins.yaml": lambda: load_pin_rows(packaged_config_path("stack_pins.yaml"))[0]["pinned"],
        "t3_seats.yaml": lambda: t3_code.timing()["renew_seconds"],
        "task_log_retention.yaml": lambda: task_log_retention.compression_settings()["min_bytes"],
        "terminal_abandon_succession.yaml": lambda: ignored_task_output.succession_streams()[0].get("codex-fixture"),
    }


@pytest.mark.parametrize(
    ("name", "valid", "expected", "invalid", "field"),
    [
        ("advisory_watch.yaml", "scan_every_minutes: 20", 20, "scan_every_minutes: 90", "scan_every_minutes"),
        ("admission_limits.json", '{"admission":{"max_live_write_workers":7}}', 7,
         '{"admission":{"max_live_write_workers":-1}}', "admission.max_live_write_workers"),
        ("agent_defaults.yaml", "accounts: {claude: {default: b}}", "b",
         "accounts: {claude: {default: invalid}}", "accounts.claude.default"),
        ("agent_fallback_substitutions.yaml", "dispatch_fallbacks: {claude: agy}", "agy",
         "dispatch_fallbacks: {claude: 1}", "dispatch_fallbacks.claude"),
        ("agent_runtime_failover.yaml",
         "chains: {codex: {cooldown_ttl_s: 125, routes: [{provider: codex}, {provider: codex, model: gpt-6.1-terra}]}}",
         125, "chains: {codex: {routes: []}}", "chains.codex.routes"),
        ("alert_owners.yaml", "owners: {TokenDataStale: CTO}", "CTO",
         "subjects: {host: {raw-box: bad.host.example}}", "subjects.host.raw-box"),
        ("brief_clauses.yaml", "clauses: {NO-TMUX: fixture}", "fixture", "clauses: {NO-TMUX: []}", "clauses.NO-TMUX"),
        ("contract_canary_accounts.yaml", "claude: a", "a", "claude: invalid", "claude"),
        ("coordinator_reporting.yaml", "streams: [{epic: 7994, name: Fixture, milestone: Sample}]", "Fixture",
         "streams: [{epic: 7994, name: Fixture, milestone: Sample, silence_minutes: -2}]", "streams[0].silence_minutes"),
        ("model_catalog.yaml", "refresh_after_days: 19", 19, "models: []", "models"),
        ("model_prices.yaml", "models: {'gpt-6.2-sol': {input: 99}}", (99.0, 99.0),
         "models: {'gpt-6.2-sol': {input: -1}}", "models.gpt-6.2-sol.input"),
        ("monitor_schedule.yaml", "lesson_report: {port: 4321}", 4321, "lesson_report: {port: closed}", "lesson_report.port"),
        ("provider_limits.yaml", "notice: {enabled: false}", False,
         """models: [{model: a, meter_name: 'a" OR', requests_per_day: 1, limit_read_on: '2026-12-27'}]""",
         "models[0].meter_name"),
        ("routing_defaults.yaml", "handoff: {default: [codex, claude]}", ["codex", "claude"], "handoff: []", "handoff"),
        ("agent_budgets.yaml", "deepseek: {warm_usd: 39}", (39, 39, 39), "deepseek: {warm_usd: -1}", "deepseek.warm_usd"),
        ("pool_pace.yaml", "unspent_headroom: {urgent_reset_hours: 65}", 65,
         "unspent_headroom: {urgent_reset_hours: 0}", "unspent_headroom.urgent_reset_hours"),
        ("area_assignments.yaml", "assignments: {infra: {driver_agent_type: fixture}}", "fixture",
         "assignments: []", "assignments"),
        ("context_profiles.yaml", "profiles: {native_codex: {cold_start_budget_tokens: 20000}}", 20000,
         "profiles: []", "profiles"),
        ("credit_lanes.yaml", "credit_max_age_s: 101", 101, "credit_max_age_s: -1", "credit_max_age_s"),
        ("driver_lanes.json", '{"claude_handoff_pct":71}', 71, '{"claude_handoff_pct":101}', "claude_handoff_pct"),
        ("fleet_communications.yaml", "message_plane: {default_mode: shadow}", "shadow",
         "message_plane: {default_mode: bad}", "message_plane.default_mode"),
        ("fleet_repos.yaml", "repos: {public: {monitor: {name: Fixture}}}", "Fixture",
         "repos: []", "repos"),
        ("fleet_taxonomy.yaml", "areas: {infra: {aliases: [fixture]}}", ("fixture",), "areas: []", "areas"),
        ("issue_streams.yaml", "streams: {fixture: {epics: [987654321]}}", [987654321], "streams: []", "streams"),
        ("launcher_stream_aliases.tsv", "fixture\tinfra-harness\tinfra\n", "infra-harness", "invalid", "line:1"),
        ("signals.yaml", "global_mode: observe", "observe", "global_mode: invalid", "global_mode"),
        ("stack_pins.yaml", "1.2.3", "1.2.3", "pins: {}", "pins"),
        ("t3_seats.yaml", "renew_seconds: 45", 45, "renew_seconds: 900", "renew_seconds"),
        ("task_log_retention.yaml", "compression: {min_bytes: 8192}", 8192,
         "compression: {min_bytes: -1}", "compression.min_bytes"),
        ("terminal_abandon_succession.yaml", 'streams: {"epic:987654321": {initiators: [codex-fixture]}}',
         "epic:987654321", "streams: []", "streams"),
    ],
)
def test_operating_reader_reloads_and_retains_last_valid_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    name: str, valid: str, expected: object, invalid: str, field: str,
) -> None:
    """Catch wheel-only reads, stale caches and invalid edits replacing a working decision."""
    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    monkeypatch.delenv("LU_FAILOVER_CONFIG", raising=False)
    read = _operating_readers()[name]
    baseline = read()
    assert baseline != expected
    if name == "stack_pins.yaml":
        base = load_config(name).data
        base["pins"][0]["pinned"] = valid
        valid = json.dumps(base)
    path = _write_override(directory, name, valid)
    assert read() == expected
    path.write_text(invalid, encoding="utf-8")
    with pytest.raises(ConfigOverrideError) as exc:
        load_config(name)
    assert exc.value.key_path == field
    assert read() == expected
    assert name in caplog.text and field in caplog.text
    path.unlink()
    assert read() == baseline


@pytest.mark.parametrize(
    ("name", "valid", "invalid", "field"),
    [
        ("model_catalog.yaml", "refresh_after_days: 19", "reviewed_on: 2026-11-31", "reviewed_on"),
        ("model_catalog.yaml", "refresh_after_days: 19", "reviewed_on: [2026-11-31]", "line:1"),
        ("model_catalog.yaml", "refresh_after_days: 19",
         "review_ladders: {medium: [[{rol: legacy_reviewers, seat: google_bounded, field: legacy_label}]]}",
         "review_ladders.medium"),
        ("model_catalog.yaml", "refresh_after_days: 19", "review_ladders: {medium: [[[nested]]]}", "review_ladders.medium"),
        ("model_catalog.yaml", "refresh_after_days: 19",
         "policy: {risk_quality_floor: {high: [frontier]}}", "policy.risk_quality_floor.high"),
        ("agent_budgets.yaml", "deepseek: {warm_usd: 39}", "claude: {agentic_pool: {starts_on: 2026-06-31}}",
         "starts_on"),
        ("agent_budgets.yaml", "deepseek: {warm_usd: 39}", "deepseek: {warm_usd: !!int invalid}", "warm_usd"),
        ("context_profiles.yaml", "profiles: {native_codex: {cold_start_budget_tokens: 20000}}",
         "profiles: {native_codex: {transport: []}}", "transport"),
    ],
)
def test_bad_yaml_scalars_and_profile_types_cannot_crash_cli_or_warm_readers(
    tmp_path, monkeypatch, capsys, name, valid, invalid, field,
) -> None:
    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    read = _operating_readers()[name]
    original = read()
    path = _write_override(directory, name, valid)
    accepted = read()
    assert accepted != original
    path.write_text(invalid)
    assert read() == accepted
    for args in (["check"], ["list"], ["show", name]):
        assert cli.main(args) != 0
        out, err = capsys.readouterr()
        assert name in out + err and field in out + err


@pytest.mark.parametrize(
    ("invalid", "field"),
    [
        ("handoff: {default: codex}", "handoff.default"),
        ("handoff: {default: 1}", "handoff.default"),
        ("handoff: {default: []}", "handoff.default"),
        ("handoff: {language: [grok]}", "handoff.language"),
        ("handoff: {default: [codxe]}", "handoff.default[0]"),
        ("pairs: [invalid]", "pairs[0]"),
        ("job_types: {orchestrate: {pair: grok-with-cluade}}", "job_types.orchestrate.pair"),
        ("job_types: {implement: {role: missing}}", "job_types.implement.role"),
    ],
)
def test_unusable_routing_must_not_replace_the_last_working_successor(tmp_path, monkeypatch, invalid, field) -> None:
    from lu_machinery.fleet import routing_policy

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    path = _write_override(directory, "routing_defaults.yaml", "handoff: {default: [codex, claude]}")
    accepted = routing_policy.resolve_job("orchestrate")
    assert accepted["handoff"] == ["codex", "claude"]
    path.write_text(invalid)
    with pytest.raises(ConfigOverrideError) as error:
        load_config(path.name)
    assert error.value.key_path == field
    assert routing_policy.resolve_job("orchestrate") == accepted


def test_monitor_recovers_from_cold_errors_and_never_reuses_stale_visibility(tmp_path, monkeypatch) -> None:
    from lu_machinery.api.config import monitor_projects

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    path = _write_override(directory, "fleet_repos.yaml", "repos: []")
    assert monitor_projects().reason == "monitor_registry_unavailable"
    path.write_text("repos: {public: {monitor: {name: Fixture}}}")
    accepted = monitor_projects()
    assert accepted.named["public"].name == "Fixture"
    duplicate = accepted.named["kube-dojo"].key
    path.write_text(json.dumps({"repos": {"public": {"monitor": {"key": duplicate}}}}))
    with pytest.raises(ConfigOverrideError, match="duplicate_monitor_key"):
        load_config(path.name)
    assert monitor_projects() == accepted
    path.write_text("repos: {public: {monitor: {visible: false}}}")
    hidden = monitor_projects()
    assert "public" in hidden.hidden and "public" not in hidden.named
    assert "public" not in hidden.active_slugs
    path.unlink()
    restored = monitor_projects()
    assert "public" in restored.named and restored.active_slugs == accepted.active_slugs


def test_current_catalog_statistics_never_report_a_retained_operating_snapshot_as_fresh(tmp_path, monkeypatch) -> None:
    from lu_machinery.api import model_stats_rows
    from lu_machinery.review.model_catalog import load_model_catalog

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    path = _write_override(directory, "model_catalog.yaml", "refresh_after_days: 19")
    assert load_model_catalog()["refresh_after_days"] == 19
    assert model_stats_rows.model_catalog_reading()["refresh_after_days"] == 19
    path.write_text("reviewed_on: 2026-11-31")
    assert load_model_catalog()["refresh_after_days"] == 19
    with model_stats_rows.pinned_catalog_reading(fresh=True):
        assert model_stats_rows.model_catalog_reading() is None
    assert load_model_catalog()["refresh_after_days"] == 19
    path.write_text("refresh_after_days: 17")
    assert model_stats_rows.model_catalog_reading()["refresh_after_days"] == 17
    assert load_model_catalog()["refresh_after_days"] == 17


def test_reader_inventory_has_no_unclassified_or_double_counted_settings() -> None:
    """A new schema cannot escape the runtime, strict review or refusal checks."""
    from lu_machinery.config_layer.loader import NON_LIVE_CONFIGS
    from lu_machinery.config_layer.schemas import _BUILTIN_SCHEMAS

    strict = ["branch_sweep.yaml", "checkout_lock.yaml", "review_tiers.yaml", "review_budget_policy.yaml", "review_parameters.yaml"]
    assert sorted([*_operating_readers(), *strict, *NON_LIVE_CONFIGS]) == sorted(_BUILTIN_SCHEMAS)


def test_pace_model_rejection_does_not_replace_the_last_usable_snapshot(tmp_path: Path, monkeypatch) -> None:
    """A syntactically valid but unusable credit reading must be refused before caching."""
    from lu_machinery.api import subscriptions

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    path = _write_override(directory, "pool_pace.yaml", "unspent_headroom: {urgent_reset_hours: 49}")
    accepted = subscriptions.read_pace_config()
    assert accepted["unspent_headroom"]["urgent_reset_hours"] == 49
    path.write_text('credit_pools: {"codex:a:credits": {reading: unknown}}')
    with pytest.raises(ConfigOverrideError, match=r"credit_pools\.codex:a:credits"):
        load_config(path.name)
    assert subscriptions.read_pace_config() == accepted


def test_pinned_or_unused_files_never_report_active_overrides(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A syntactically valid copy of a pinned input must not appear usable in list, show or check."""
    from lu_machinery.config_layer.loader import NON_LIVE_CONFIGS, packaged_config_path

    directory = _make_override_dir(tmp_path)
    for name in NON_LIVE_CONFIGS:
        (directory / name).write_bytes(packaged_config_path(name).read_bytes())
    args = ["--override-dir", str(directory)]
    assert cli.main([*args, "list", "--json"]) == 1
    listed = {row["name"]: row for row in json.loads(capsys.readouterr().out)["configs"]}
    for name, reason in NON_LIVE_CONFIGS.items():
        assert listed[name]["status"] == "refused" and not listed[name]["has_override"]
        assert reason in listed[name]["reason"]
        for verb in ("show", "check"):
            assert cli.main([*args, verb, name, "--json"]) == 1
            reply = json.loads(capsys.readouterr().out)
            failure = reply["results"][0] if verb == "check" else reply
            assert failure["code"] == "not_live_settable"
            assert failure["file"] == str(directory / name) and reason in failure["message"]


def test_last_good_cannot_cross_bindings_or_override_trust_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache hit cannot leak another binding, a caller mutation or an untrusted file."""
    from lu_machinery.fleet.prepaid_status import load_prepaid_budgets

    first, other = _make_override_dir(tmp_path), _make_override_dir(tmp_path, "other")
    monkeypatch.setenv(CONFIG_DIR_ENV, str(first))
    path = _write_override(first, "agent_budgets.yaml", "deepseek: {warm_usd: 34}")
    data = load_prepaid_budgets()
    assert data["deepseek"]["warm_usd"] == 34
    data["deepseek"]["warm_usd"] = 0
    path.write_text("deepseek: {warm_usd: invalid}")
    assert load_prepaid_budgets()["deepseek"]["warm_usd"] == 34
    path.chmod(0o666)
    with pytest.raises(ConfigTrustError):
        load_prepaid_budgets()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(other))
    _write_override(other, path.name, "deepseek: {warm_usd: invalid}")
    with pytest.raises(ConfigOverrideError, match=r"deepseek\.warm_usd"):
        load_prepaid_budgets()


def _bypasses(source: str, names: set[str]) -> list[tuple[int, str]]:
    """Trace config paths through bindings to unmediated file I/O."""
    paths: dict[str, set[str]] = {}

    def files(expr: ast.AST) -> set[str]:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value.rsplit("/", 1)[-1]} & names
        if isinstance(expr, ast.Name):
            return paths.get(expr.id, set())
        if isinstance(expr, ast.Call) and ast.unparse(expr.func).split(".")[-1] not in {
            "Path", "machinery_path", "packaged_config_path", "joinpath", "join", "resolve", "files",
        }:
            return set()
        return set().union(*(files(child) for child in ast.iter_child_nodes(expr)))

    nodes = list(ast.walk(ast.parse(source)))
    for node in sorted(nodes, key=lambda n: getattr(n, "lineno", 0)):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    paths.setdefault(target.id, set()).update(files(node.value))
    # Follow raw helper arguments too, e.g. read_file(machinery_path(...)).
    raw_args: dict[str, set[int]] = {}
    for fn in nodes:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(fn):
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and (
                inner.func.attr in {"open", "read_text", "read_bytes"} and isinstance(inner.func.value, ast.Name)
            ):
                for i, param in enumerate(fn.args.args):
                    if param.arg == inner.func.value.id:
                        raw_args.setdefault(fn.name, set()).add(i)

    hits: list[tuple[int, str]] = []
    for call in nodes:
        if not isinstance(call, ast.Call):
            continue
        if isinstance(call.func, ast.Attribute) and call.func.attr in {"read_bytes", "read_text", "open"}:
            bound = files(call.func.value)
        elif isinstance(call.func, ast.Name) and call.func.id == "open" and call.args:
            bound = files(call.args[0])
        elif isinstance(call.func, ast.Name) and call.func.id in raw_args:
            bound = set().union(*(files(call.args[i]) for i in raw_args[call.func.id] if i < len(call.args)))
        else:
            continue
        hits.extend((call.lineno, name) for name in sorted(bound))
    return hits


@pytest.mark.repo_wide
def test_no_new_raw_packaged_reads() -> None:
    """Catch new readers even in modules which already contain a valid config_layer call."""
    from collections import Counter

    from lu_machinery.config_layer.schemas import _BUILTIN_SCHEMAS

    names = set(_BUILTIN_SCHEMAS)
    assert names == set(list_packaged_configs())
    root = machinery_root()
    assert (root / "config_layer/loader.py").is_file(), "missing production tree for bypass census"
    # Count individual sinks. A second unmediated read of the same input is a regression.
    allowed = Counter({
        ("config.py", "admission_limits.json"): 1,  # import defaults only, #2798
        ("review/findings_db.py", "review_parameters.yaml"): 1,  # explicit path branch
        ("config_layer/schemas.py", "review_tiers.yaml"): 1,  # immutable lower bound
        ("config_layer/schemas.py", "model_catalog.yaml"): 1,  # immutable lower bound
        ("ci/audit_dependencies.py", "pip-audit-ignore.yaml"): 2,  # repository policy
        ("opsec/prepublish.py", "fleet_repos.yaml"): 1,  # publication allowlist
    })
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if not any(name in source for name in names):
            continue
        for line, name in _bypasses(source, names):
            key = path.relative_to(root).as_posix(), name
            assert allowed[key] > 0, f"{key[0]}:{line} reads {name} outside config_layer"
            allowed[key] -= 1


@pytest.mark.parametrize("sink", ["path.read_text()", "path.read_bytes()", "open(path)", "path.open()"])
def test_bypass_detector_catches_second_unmediated_reader(sink: str) -> None:
    """Catch blind spots when a correct load sits beside a direct read through a variable."""
    source = (
        'ok = load_config("agent_defaults.yaml")\n'
        'base = machinery_path("config") / "agent_defaults.yaml"\n'
        f'path = base\nraw = {sink}'
    )
    assert _bypasses(source, {"agent_defaults.yaml"}) == [(4, "agent_defaults.yaml")]


def test_bypass_detector_follows_reader_argument() -> None:
    """A raw helper must not hide a packaged path supplied by its caller."""
    source = 'def read(path): return path.read_text()\nread(machinery_path("config/agent_budgets.yaml"))'
    assert _bypasses(source, {"agent_budgets.yaml"}) == [(2, "agent_budgets.yaml")]


def test_shell_and_python_resolve_the_same_live_stream(tmp_path: Path) -> None:
    """Shell launches must see both changed alias targets and changed epic bindings."""
    directory = _make_override_dir(tmp_path)
    _write_override(directory, "launcher_stream_aliases.tsv", "fixture\tfixture-stream\tfixture-lane\n")
    _write_override(directory, "issue_streams.yaml", "streams: {fixture-stream: {epics: [987654321]}}")
    script = machinery_path("lib/handoff_identity.sh")
    env = {
        **os.environ,
        CONFIG_DIR_ENV: str(directory),
        "LU_PYTHON": sys.executable,
        "LEARN_UKRAINIAN_PYTHON": sys.executable,
    }
    env.pop("HANDOFF_ISSUE_STREAMS_YAML", None)
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && launcher_selector_resolve fixture', "launcher", str(script)],
        env=env, text=True, capture_output=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "fixture-lane\tepic:987654321\n"


def test_settings_cannot_replace_pinned_authority(tmp_path: Path) -> None:
    """An otherwise well-formed settings edit cannot redefine commands, credentials or eligible seats."""
    directory = _make_override_dir(tmp_path)
    for name, keys, value in [
        ("driver_lanes.json", ("guard_sender",), "different-sender"),
        ("credit_lanes.yaml", ("lanes", "codex", "allowed_models"), ["different-model"]),
        ("fleet_repos.yaml", ("repos", "public", "local_name"), "different-repo"),
        ("fleet_communications.yaml", ("formal_review_eligibility_source",), "different-policy"),
        ("stack_pins.yaml", ("pins", 0, "cli_health"), {}),
    ]:
        data = load_config(name, env={}).data
        row = data
        for key in keys[:-1]:
            row = row[key]
        row[keys[-1]] = value
        _write_override(directory, name, json.dumps({"merge_mode": "replace", **data}))
        with pytest.raises(ConfigOverrideError) as error:
            load_config(name, override_dir=directory)
        assert error.value.key_path.endswith(str(keys[-1])) or error.value.key_path == "lanes"


@pytest.mark.parametrize(("key", "value"), [
    ("recent_hours", "0"), ("recent_hours", ".nan"), ("max_failed", "-1"), ("max_done", "1.5"), ("max_dnoe", "3"),
])
def test_worker_list_limits_refuse_a_value_that_would_empty_or_flood_the_list(tmp_path: Path, key: str, value: str) -> None:
    """A mistyped limit of the T3 worker list is refused by name. A valid one overrides only itself."""
    directory = _make_override_dir(tmp_path)
    _write_override(directory, "fleet_communications.yaml", f"t3_worker_feed: {{{key}: {value}}}")
    with pytest.raises(ConfigOverrideError, match=rf"t3_worker_feed.*{key}"):
        load_config("fleet_communications.yaml", override_dir=directory)
    _write_override(directory, "fleet_communications.yaml", "t3_worker_feed: {max_failed: 5}")
    limits = load_config("fleet_communications.yaml", override_dir=directory).data["t3_worker_feed"]
    assert limits == {**load_config("fleet_communications.yaml", env={}).data["t3_worker_feed"], "max_failed": 5}


def test_recreated_directory_cannot_inherit_last_valid_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An invalid file under a new directory at the old name cannot inherit the prior authority."""
    from lu_machinery.fleet.prepaid_status import load_prepaid_budgets

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    _write_override(directory, "agent_budgets.yaml", "deepseek: {warm_usd: 34}")
    assert load_prepaid_budgets()["deepseek"]["warm_usd"] == 34
    directory.rename(tmp_path / "old")
    _write_override(_make_override_dir(tmp_path), "agent_budgets.yaml", "deepseek: {warm_usd: invalid}")
    with pytest.raises(ConfigOverrideError, match=r"deepseek\.warm_usd"):
        load_prepaid_budgets()


def test_warm_recipient_roster_follows_packaged_assignments_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old roster must not retain removed recipients after a same-process registry edit."""
    from lu_machinery.fleet_comms import authority

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    monkeypatch.setattr(authority, "_ROSTER_CACHE", {})
    original, complete = authority._load_roster()
    assert complete and "fixture-reader" not in original
    path = _write_override(directory, "area_assignments.yaml", "external_recipients: [fixture-reader]")
    assert "fixture-reader" in authority._registered_recipients()
    path.write_text("external_recipients: [fixture-new]")
    fresh, complete = authority._load_roster()
    assert complete and "fixture-new" in fresh and "fixture-reader" not in fresh
    path.write_text("external_recipients: [fixture-new, fixture-new]")
    assert authority._load_roster() == (fresh, True)
    path.unlink()
    assert authority._load_roster() == (original, True)


def test_fleet_repos_credits_map_schema_validation(tmp_path: Path) -> None:
    """Defect class: fleet_repos.yaml accepts an absolute or traversal credits_map path instead of failing closed."""
    from lu_machinery.config_layer.schemas import _validate_fleet_repos

    valid = {
        "version": 1,
        "repos": {
            "demo": {
                "github": "example/demo",
                "local_name": "demo",
                "credits_map": "credits/surfaces.v1.json",
            }
        },
    }
    _validate_fleet_repos(valid, tmp_path / "fleet_repos.yaml")

    for bad_path in ("/etc/passwd", "../credits/surfaces.v1.json", "credits\\surfaces.v1.json", ""):
        bad = {
            "version": 1,
            "repos": {
                "demo": {
                    "github": "example/demo",
                    "local_name": "demo",
                    "credits_map": bad_path,
                }
            },
        }
        with pytest.raises(ConfigOverrideError, match=r"repos\.demo\.credits_map"):
            _validate_fleet_repos(bad, tmp_path / "fleet_repos.yaml")


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ("snapshots: {'ops:alerts': {stale_after_s: 30}}", "snapshots.ops:alerts.stale_after_s"),
        ("snapshots: {'ops:alerts': {interval_s: 120}}", "snapshots.ops:alerts.stale_after_s"),
        ("snapshots: {'ops:alerts': {stale_after_s: unknown}}", "snapshots.ops:alerts.stale_after_s"),
        ("snapshots: {'ops:alerts': {timeout_s: 0}}", "snapshots.ops:alerts.timeout_s"),
        ("snapshots: {'ops:alerts': {retries: 1}}", "snapshots.ops:alerts.retries"),
        ("routing_budget: {stale_after_s: 120}", "snapshots.routing-budget:acp.stale_after_s"),
        ("meters: {refresh_s: 1800}", "meters.stale_after_s"),
        ("lesson_report: {stale_after_s: 300}", "lesson_report.stale_after_s"),
        ("metrics: {stale_after_s: 45}", "metrics.stale_after_s"),
        ("collector: {heartbeat_stale_after_s: 10}", "collector.heartbeat_stale_after_s"),
        ("collector: {restart_backoff_s: []}", "collector.restart_backoff_s"),
        ("collector: {restart_backoff_s: [1, 0]}", "collector.restart_backoff_s[1]"),
        ("collector: {concurrency: 1.5}", "collector.concurrency"),
        ("snapshots: {'invented:row': {interval_s: 1, stale_after_s: 2, timeout_s: 1}}", "snapshots"),
        ("visibility: {stale_after_s: 211}", "visibility.stale_after_s"),
        ("visibility: {future_skew_s: 6}", "visibility.future_skew_s"),
        ("{merge_mode: replace, schema_version: monitor-schedule.v1}", "collector"),
    ],
)
def test_monitor_schedule_refuses_an_unusable_row(tmp_path: Path, override: str, field: str) -> None:
    """Defect class: a reading is stale before its next refresh, a missing key is accepted, or a host extends
    how long a proof that a repository is public stays good."""
    directory = _make_override_dir(tmp_path)
    _write_override(directory, "monitor_schedule.yaml", override)
    with pytest.raises(ConfigOverrideError) as exc:
        load_config("monitor_schedule.yaml", override_dir=directory)
    assert exc.value.key_path == field


def _assert_same_value_and_types(left: object, right: object, path: str = "<root>") -> None:
    assert type(left) is type(right), f"type mismatch at {path}: {type(left).__name__} != {type(right).__name__}"
    if isinstance(left, dict) and isinstance(right, dict):
        assert list(left.keys()) == list(right.keys()), f"key mismatch at {path}"
        for key in left:
            _assert_same_value_and_types(left[key], right[key], f"{path}.{key}")
    elif isinstance(left, list) and isinstance(right, list):
        assert len(left) == len(right), f"length mismatch at {path}"
        for idx, (a, b) in enumerate(zip(left, right, strict=True)):
            _assert_same_value_and_types(a, b, f"{path}[{idx}]")
    else:
        assert left == right, f"value mismatch at {path}: {left!r} != {right!r}"


def test_strict_yaml_loader_prefers_c_loader_and_falls_back_to_python_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: config_layer stays on pure-Python SafeLoader when CSafeLoader is present,
    or fails to fall back to SafeLoader when CSafeLoader is absent."""
    import yaml

    from lu_machinery.config_layer.loader import _get_strict_yaml_loader, read_runtime_yaml

    assert hasattr(yaml, "CSafeLoader"), "test environment must provide libyaml CSafeLoader"
    c_strict = _get_strict_yaml_loader()
    assert issubclass(c_strict, yaml.CSafeLoader)

    external = tmp_path / "external.yaml"
    external.write_text("alpha: 1\nbeta:\n  - true\n  - text\n", encoding="utf-8")
    c_external = read_runtime_yaml(external)

    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    py_strict = _get_strict_yaml_loader()
    assert issubclass(py_strict, yaml.SafeLoader)
    assert py_strict is not c_strict
    assert read_runtime_yaml(external) == c_external


def test_all_packaged_yaml_settings_parse_identically_with_c_and_python_loaders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: CSafeLoader and SafeLoader diverge in parsed values or scalar types
    on any packaged YAML settings file."""
    import yaml

    from lu_machinery.config_layer.loader import _get_strict_yaml_loader, _parse_structured

    assert hasattr(yaml, "CSafeLoader"), "test environment must provide libyaml CSafeLoader"
    cfg_dir = machinery_path("config")
    yaml_paths = sorted(p for p in cfg_dir.iterdir() if p.is_file() and p.suffix.lower() in {".yaml", ".yml"})
    assert len(yaml_paths) >= 30

    assert issubclass(_get_strict_yaml_loader(), yaml.CSafeLoader)
    c_parsed = {path.name: _parse_structured(path.read_bytes(), path) for path in yaml_paths}

    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    assert issubclass(_get_strict_yaml_loader(), yaml.SafeLoader)
    for path in yaml_paths:
        py_data = _parse_structured(path.read_bytes(), path)
        _assert_same_value_and_types(c_parsed[path.name], py_data, path.name)


@pytest.mark.parametrize(
    ("filename", "body", "expected_key"),
    [
        ("pool_pace.yaml", "subscription_pools:\n  'claude:a':\n    deplete_within_hours: 999\n", "subscription_pools.claude:a.deplete_within_hours"),
        ("review_budget_policy.yaml", "repositories:\n  example/repo:\n    review_rounds: true\n    basis: 'bool for int'\n", "repositories.example/repo.review_rounds"),
        ("review_budget_policy.yaml", "repositories:\n  example/repo:\n    review_rounds: 9\n    basis: 'exceeds max 5'\n", "repositories.example/repo.review_rounds"),
        ("credit_lanes.yaml", "unknown_typo_key: 123\n", "unknown_typo_key"),
        ("credit_lanes.yaml", "near_cap_remaining_pct: .nan\n", "near_cap_remaining_pct"),
        ("pool_pace.yaml", "merge_mode: invalid_mode\n", "merge_mode"),
        ("pool_pace.yaml", "subscription_pools:\n  'claude:a':\n    window_hours: 168\n    window_hours: 100\n", "line:4"),
        ("pool_pace.yaml", "base: &b\n  window_hours: 168\nsubscription_pools:\n  <<: *b\n  window_hours: 100\n", "line:5"),
        ("pool_pace.yaml", "- not-a-mapping\n", "<root>"),
        ("model_catalog.yaml", "reviewed_on: 2026-11-31\n", "line:1"),
        ("model_catalog.yaml", "reviewed_on: [2026-11-31]\n", "line:1"),
        ("agent_budgets.yaml", "deepseek: {warm_usd: !!int invalid}\n", "line:1"),
        ("pool_pace.yaml", "a: [1, 2\n", "line:2"),
        ("pool_pace.yaml", "a:\n\t- b\n", "line:2"),
        ("pool_pace.yaml", "!!python/object/apply:os.system ['true']\n", "line:1"),
        ("pool_pace.yaml", "---\na: 1\n---\nb: 2\n", "line:3"),
        ("pool_pace.yaml", "{[1, 2]: a}\n", "<root>"),
        ("pool_pace.yaml", "1: not-a-string-key\n", "1"),
        ("pool_pace.yaml", "[" * 35 + "1" + "]" * 35 + "\n", "[0]" * 33),
    ],
)
def test_c_and_python_yaml_loaders_refuse_same_malformed_inputs_with_same_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    body: str,
    expected_key: str,
) -> None:
    """Defect class: CSafeLoader silently accepts duplicate keys, bad scalars, or malformed YAML
    that SafeLoader refuses, or drops the error code, file path, or line/key location."""
    import yaml

    from lu_machinery.config_layer.loader import _get_strict_yaml_loader

    assert hasattr(yaml, "CSafeLoader"), "test environment must provide libyaml CSafeLoader"
    override_dir = _make_override_dir(tmp_path)
    override_file = _write_override(override_dir, filename, body)

    assert issubclass(_get_strict_yaml_loader(), yaml.CSafeLoader)
    with pytest.raises(ConfigOverrideError) as c_exc:
        load_config(filename, override_dir=override_dir)

    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    assert issubclass(_get_strict_yaml_loader(), yaml.SafeLoader)
    with pytest.raises(ConfigOverrideError) as py_exc:
        load_config(filename, override_dir=override_dir)

    assert c_exc.value.code == py_exc.value.code
    assert c_exc.value.file_path == py_exc.value.file_path == str(override_file)
    assert c_exc.value.key_path == py_exc.value.key_path == expected_key


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ("models: {'gpt-6.2-sol': {date: '2026-02-30'}}", "models.gpt-6.2-sol.date"),
        ("models: {'gpt-6.2-sol': {source: '   '}}", "models.gpt-6.2-sol.source"),
        ("models: {'gpt-6.2-sol': {output: -0.5}}", "models.gpt-6.2-sol.output"),
        ("models: {'gpt-6.2-sol': {long_context: {threshold_input_tokens: 0}}}",
         "models.gpt-6.2-sol.long_context.threshold_input_tokens"),
        ("models: {default: {date: '2026-12-25', source: 'test', input: 1, output: 2}}", "models.default"),
        ("models: {unknown: {date: '2026-12-25', source: 'test', input: 1, output: 2}}", "models.unknown"),
        ("models: {invented-a: {date: '2026-12-25', source: 'test', input: 1, output: 2, aliases: ['gpt-6.2-sol']}}",
         "models.invented-a.aliases[0]"),
        ("credit_estimates: {codex_alert_fraction: 1.0}", "credit_estimates.codex_alert_fraction"),
        ("credit_estimates: {gemini_alert_fraction: 0}", "credit_estimates.gemini_alert_fraction"),
        ("cost_report: {prompt_bloat_threshold_chars: 0}", "cost_report.prompt_bloat_threshold_chars"),
        ("{merge_mode: replace, schema_version: model-prices.v1}", "claude_multipliers"),
    ],
)
def test_model_prices_schema_refuses_unusable_entries(tmp_path: Path, override: str, field: str) -> None:
    """Defect class: malformed dates, missing provenance, reserved fallback rates, duplicate aliases or
    invalid thresholds enter model_prices.yaml instead of failing validation with file and key."""
    directory = _make_override_dir(tmp_path)
    _write_override(directory, "model_prices.yaml", override)
    with pytest.raises(ConfigOverrideError) as exc:
        load_config("model_prices.yaml", override_dir=directory)
    assert exc.value.key_path == field


def test_packaged_model_prices_covers_every_active_paid_catalog_model() -> None:
    """Defect class: an active pay-per-use catalog model is added without a dated, sourced price entry
    in model_prices.yaml, or the deleted legacy cost_rates.yaml table reappears."""
    from lu_machinery.fleet.prepaid_status import load_model_prices
    from lu_machinery.telemetry.cost_report import load_cost_rates

    assert not (machinery_root() / "telemetry" / "cost_rates.yaml").exists()

    catalog = load_config("model_catalog.yaml", env={}).data
    prices_doc = load_config("model_prices.yaml", env={}).data
    prices = load_model_prices(env={})
    report_rates = load_cost_rates()

    # Active catalog models not paid per token by use (subscription-only refused or open-weight).
    unpriced_active = {"grok-4.7", "google-ais/gemma-4-31b-it"}
    for model_id, entry in catalog["models"].items():
        if entry.get("lifecycle") != "active" or model_id in unpriced_active:
            continue
        assert model_id in prices_doc["models"], f"active paid catalog model {model_id!r} missing from model_prices.yaml"
        row = prices_doc["models"][model_id]
        assert row["date"] and row["source"]
        assert prices.lookup(model_id) is not None
        assert model_id in report_rates
        for wire_id in (entry.get("routing_wire_ids") or {}).values():
            assert prices.lookup(wire_id) is not None, f"wire id {wire_id!r} of {model_id!r} unresolved"
        for rt_id in entry.get("runtime_model_ids") or ():
            assert prices.lookup(rt_id) is not None, f"runtime id {rt_id!r} of {model_id!r} unresolved"


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ("schema_version: wrong.v2", "schema_version"),
        ("compression: {min_age_days: 0.5}", "compression.min_age_days"),
        ("compression: {min_bytes: -1}", "compression.min_bytes"),
        ("compression: {min_bytes: true}", "compression.min_bytes"),
        ("compression: {unknown_key: 1}", "compression.unknown_key"),
    ],
)
def test_task_log_retention_config_refuses_invalid_values_and_floor_weakening(
    tmp_path: Path, override: str, field: str,
) -> None:
    """Defect class: task_log_retention.yaml accepts an age below the 1-day floor, invalid min_bytes, or unknown keys."""
    directory = _make_override_dir(tmp_path)
    _write_override(directory, "task_log_retention.yaml", override)
    with pytest.raises(ConfigOverrideError) as exc:
        load_config("task_log_retention.yaml", override_dir=directory)
    assert exc.value.key_path == field




def test_private_owner_override_rejects_duplicate_area_ids(tmp_path: Path) -> None:
    """A private registration must not overwrite an existing ticket-backed area."""
    folder = _make_override_dir(tmp_path)
    name = "coordinator_reporting.yaml"
    _write_override(folder, name, "external_areas: [{id: example, name: Example, lead: Visitor}]")
    assert load_config(name, override_dir=folder).data["external_areas"][0]["lead"] == "Visitor"
    _write_override(folder, name, "external_areas: [{id: routing, name: Example, lead: Visitor}]")
    with pytest.raises(ConfigOverrideError, match="external_areas"):
        load_config(name, override_dir=folder)
