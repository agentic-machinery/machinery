import json
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from lu_machinery import deploy_codex_home as deployer
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

CURRENT_SOL = current_sol()


@pytest.fixture
def source(tmp_path):
    root = tmp_path.resolve() / "source"
    (root / "agents").mkdir(parents=True)
    (root / "AGENTS.md").write_text("Reusable instructions.\n")
    (root / "config.toml").write_text(
        'model = "gpt-6.1-terra"\nmodel_reasoning_effort = "high"\n[agents]\n'
        'default_subagent_model = "gpt-6.1-terra"\n'
        'default_subagent_reasoning_effort = "high"\n'
    )
    for name, (model, effort, sandbox) in deployer.profile_roles().items():
        (root / f"agents/{name}.toml").write_text(
            f'name = "{name}"\nmodel = "{model}"\n'
            'description = "Bounded role"\ndeveloper_instructions = "Stay within owned paths."\n'
            f'model_reasoning_effort = "{effort}"\nsandbox_mode = "{sandbox}"\n'
        )
    return root


def snapshot(root):
    if not root.exists():
        return None
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    }


def test_preservation_idempotence_backups(source):
    home = source.parent / "home"
    home.mkdir()
    original = (
        b'# keep comment\nmodel = "old" # picker\nmodel_reasoning_effort = "xhigh" # effort\n'
        b"future = {enabled = true, values = [1, 2]}\n"
        b'[agents]\nmax_threads = 9\ndefault_subagent_model = "old" # worker\n'
        b'[mcp_servers.private]\nurl = "private-sentinel"\n'
    )
    config = home / "config.toml"
    config.write_bytes(original)
    config.chmod(0o640)
    (home / "auth.json").write_text("untouched")
    (home / "agents").mkdir()
    legacy = home / "agents/luna_worker_max.toml"
    legacy.write_text("Retired locally only after manual review.\n")
    assert deployer.deploy(source, home) == 0
    result = tomllib.loads(config.read_text())
    assert result["model_reasoning_effort"] == "high"
    assert result["agents"]["default_subagent_model"] == "gpt-6.1-terra"
    assert result["future"] == {"enabled": True, "values": [1, 2]}
    assert result["agents"]["max_threads"] == 9
    assert result["mcp_servers"]["private"]["url"] == "private-sentinel"
    assert "# picker\n" in config.read_text()
    assert "# effort\n" in config.read_text()
    assert "# worker\n" in config.read_text()
    assert (home / "auth.json").read_text() == "untouched"
    assert legacy.read_text() == "Retired locally only after manual review.\n"
    assert stat.S_IMODE(config.stat().st_mode) == 0o640
    (run,) = (home / ".deploy-backups").iterdir()
    assert (run / "config.toml").read_bytes() == original
    assert stat.S_IMODE((run / "config.toml").stat().st_mode) == 0o600
    assert stat.S_IMODE(run.stat().st_mode) == 0o700
    receipt = json.loads((run / "receipt.json").read_text())
    assert receipt["status"] == "complete"
    entry = next(e for e in receipt["changes"] if e["path"] == "config.toml")
    assert entry["original_mode"] == 0o640
    before = snapshot(home)
    assert deployer.deploy(source, home) == 0
    assert deployer.deploy(source, home, check=True) == 0
    assert snapshot(home) == before


def test_read_only_clean_install(source):
    home = source.parent / "missing"
    assert deployer.deploy(source, home, dry_run=True) == 0
    assert deployer.deploy(source, home, check=True) == 1
    assert not home.exists()
    assert deployer.deploy(source, home) == 0
    assert tomllib.loads((home / "config.toml").read_text()) == deployer.approved_config()
    assert (home / "AGENTS.md").read_bytes() == (source / "AGENTS.md").read_bytes()
    for name in deployer.profile_roles():
        assert (home / f"agents/{name}.toml").is_file()
    before = snapshot(home)
    (source / "AGENTS.md").write_text("changed")
    assert deployer.deploy(source, home, check=True) == 1
    assert deployer.deploy(source, home, dry_run=True) == 0
    assert snapshot(home) == before


@pytest.mark.parametrize("name", ["astra_worker_low", "astra_red_team_high"])
def test_superseded_profiles_must_be_retired_before_deployment(source, name):
    home = source.parent / "home"
    agents = home / "agents"
    agents.mkdir(parents=True)
    old = agents / f"{name}.toml"
    old.write_text("existing managed profile\n")
    before = snapshot(home)

    assert deployer.deploy(source, home, dry_run=True) == 0
    assert deployer.deploy(source, home, check=True) == 1
    with pytest.raises(deployer.DeployError, match="superseded profiles"):
        deployer.deploy(source, home)
    assert snapshot(home) == before

    backup = home / "retired"
    backup.mkdir(mode=0o700)
    old.rename(backup / old.name)
    assert deployer.deploy(source, home) == 0
    assert (backup / old.name).read_text() == "existing managed profile\n"


def test_legacy_source_cannot_silently_leave_a_superseded_advisor_active(source):
    home = source.parent / "home"
    for role in ("advisor", "coder"):
        (source / f"agents/astra_{role}_high.toml").unlink()
    assert deployer.deploy(source, home) == 0
    assert len(list((home / "agents").glob("*.toml"))) == 8
    assert deployer.deploy(source, home, check=True) == 0

    advisor = home / "agents/astra_advisor_high.toml"
    advisor.write_text('model = "gpt-6.2-astra"\n')
    before = snapshot(home)
    assert deployer.deploy(source, home, check=True) == 1
    with pytest.raises(deployer.DeployError, match="superseded profiles"):
        deployer.deploy(source, home)
    assert snapshot(home) == before


@pytest.mark.parametrize("missing", ["astra_advisor_high", "astra_coder_high"])
def test_incomplete_astra_pair_cannot_partially_upgrade_home(source, missing):
    home = source.parent / "home"
    (source / f"agents/{missing}.toml").unlink()
    with pytest.raises(deployer.DeployError, match="advisor and coder together"):
        deployer.deploy(source, home)
    assert not home.exists()


@pytest.mark.parametrize(
    "config",
    [
        "model = [broken",
        "agents = {max_threads = 8}\n",
        '"model" = "old"\n',
        '"model_reasoning_effort" = "high"\n',
        "model_reasoning_effort = 3\n",
        'model_reasoning_effort = """high"""\n',
        'agents = "invalid"\n',
    ],
)
def test_bad_or_unsupported_config_writes_nothing(source, config):
    home = source.parent / "home"
    home.mkdir()
    (home / "config.toml").write_text(config)
    before = snapshot(home)
    with pytest.raises(deployer.DeployError):
        deployer.deploy(source, home)
    assert snapshot(home) == before
    assert not (home / ".deploy-backups").exists()


@pytest.mark.parametrize(
    "relative,content",
    [
        ("config.toml", f'model = "{CURRENT_SOL}"\n'),
        ("config.toml", "[bad"),
        ("agents/sol_coder_high.toml", "model = [broken"),
        ("AGENTS.md", ""),
    ],
)
def test_bad_source_writes_nothing(source, relative, content):
    (source / relative).write_text(content)
    home = source.parent / "home"
    with pytest.raises(deployer.DeployError):
        deployer.deploy(source, home)
    assert not home.exists()


@pytest.mark.parametrize("location", ["root", "agents", "config.toml", ".deploy-backups"])
def test_target_symlinks_refused(source, location):
    home = source.parent / "home"
    outside = source.parent / "outside"
    outside.mkdir()
    if location == "root":
        home.symlink_to(outside, target_is_directory=True)
    else:
        home.mkdir()
        (home / location).symlink_to(outside, target_is_directory=True)
    with pytest.raises(deployer.DeployError, match="symlink"):
        deployer.deploy(source, home)
    assert list(outside.iterdir()) == []


def test_source_symlink_refused(source):
    (source / "agents/alias.toml").symlink_to(source / "agents/sol_coder_high.toml")
    home = source.parent / "home"
    with pytest.raises(deployer.DeployError, match="symlink"):
        deployer.deploy(source, home)
    assert not home.exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", "gpt-5.5"),
        ("name", "wrong-name"),
        ("description", " "),
        ("developer_instructions", ""),
        ("model_reasoning_effort", "unknown"),
        ("sandbox_mode", "danger-full-access"),
        ("model", None),
        ("name", None),
        ("description", None),
        ("developer_instructions", None),
        ("model_reasoning_effort", None),
        ("sandbox_mode", None),
    ],
)
def test_invalid_profile_cannot_write(source, field, value):
    profile = source / "agents/sol_coder_high.toml"
    data = tomllib.loads(profile.read_text())
    if value is None:
        del data[field]
    else:
        data[field] = value
    profile.write_text("".join(f"{key} = {json.dumps(item)}\n" for key, item in data.items()))
    home = source.parent / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text("existing instructions")
    before = snapshot(home)
    with pytest.raises(deployer.DeployError, match="source profile"):
        deployer.deploy(source, home)
    assert snapshot(home) == before
    assert not (home / ".deploy-backups").exists()


def test_partial_failure_retains_recovery(source, monkeypatch):
    home = source.parent / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text("old instructions")
    (home / "config.toml").write_text('model = "old"\n')
    real_write = deployer.atomic_write

    def failing_write(path, data, mode=0o600):
        if path == home / "config.toml":
            raise OSError("sensitive-path-must-not-escape")
        return real_write(path, data, mode)

    monkeypatch.setattr(deployer, "atomic_write", failing_write)
    with pytest.raises(deployer.DeployError, match="may be partial") as caught:
        deployer.deploy(source, home)
    assert "sensitive" not in str(caught.value)
    (run,) = (home / ".deploy-backups").iterdir()
    assert (run / "AGENTS.md").read_text() == "old instructions"
    assert (run / "config.toml").read_text() == 'model = "old"\n'
    assert json.loads((run / "receipt.json").read_text())["status"] == "partial_failure"


@pytest.mark.parametrize("name", deployer.profile_roles())
@pytest.mark.parametrize("field", ["model", "model_reasoning_effort", "sandbox_mode"])
def test_role_matrix_cannot_be_swapped(source, name, field):
    profile = source / f"agents/{name}.toml"
    data = tomllib.loads(profile.read_text())
    alternatives = {
        "model": ["gpt-6-luna", CURRENT_SOL],
        "model_reasoning_effort": ["low", "medium", "high"],
        "sandbox_mode": ["read-only", "workspace-write"],
    }
    data[field] = next(value for value in alternatives[field] if value != data[field])
    profile.write_text("".join(f"{key} = {json.dumps(item)}\n" for key, item in data.items()))
    home = source.parent / "home"
    with pytest.raises(deployer.DeployError, match="approved model, effort, and sandbox"):
        deployer.deploy(source, home)
    assert not home.exists()


def test_swapped_astra_names_cannot_overwrite_existing_home(source):
    home = source.parent / "home"
    assert deployer.deploy(source, home) == 0
    before = snapshot(home)
    advisor = source / "agents/astra_advisor_high.toml"
    advisor.write_text(advisor.read_text().replace("astra_advisor_high", "astra_coder_high"))
    with pytest.raises(deployer.DeployError, match="name must match"):
        deployer.deploy(source, home)
    assert snapshot(home) == before


@pytest.mark.usefixtures("configured_roots")
def test_canonical_cli_deploy_preserves_config_and_replays(tmp_path):
    """A managed advisor upgrade must keep a private original and preserve other roles and settings."""
    home = tmp_path / "home"
    (home / "agents").mkdir(parents=True)
    advisor = home / "agents/astra_advisor_high.toml"
    legacy = b'name = "astra_advisor_high"\nmodel = "gpt-6.2-astra"\nsandbox_mode = "read-only"\n'
    advisor.write_bytes(legacy)
    sentinel = (
        '# sentinel comment\n[features.multi_agent_v2]\nenabled = true\n'
        'tool_namespace = "agents"\n'
        '[agents]\nmax_threads = 9\n[profiles.custom]\n'
        'model_reasoning_effort = "xhigh" # nested sentinel\n'
    )
    (home / "config.toml").write_text(sentinel)
    cli = [sys.executable, str(Path(deployer.__file__)), "--codex-home", str(home)]
    before = snapshot(home)
    drift = subprocess.run([*cli, "--check"], capture_output=True, text=True, timeout=60)
    assert drift.returncode == 1
    assert "agents/astra_advisor_high.toml: drift" in drift.stdout
    assert snapshot(home) == before
    result = subprocess.run(cli, capture_output=True, text=True, check=True, timeout=60)
    assert "agents/sol_advisor_high.toml: changed" in result.stdout
    (backup,) = (home / ".deploy-backups").glob("*/agents/astra_advisor_high.toml")
    assert backup.read_bytes() == legacy
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    config = tomllib.loads((home / "config.toml").read_text())
    assert config["model"] == "gpt-6.1-terra"
    assert config["model_reasoning_effort"] == "high"
    assert config["agents"] == {
        "max_threads": 9, "default_subagent_model": "gpt-6.1-terra",
        "default_subagent_reasoning_effort": "high",
    }
    assert config["features"]["multi_agent_v2"] == {"enabled": True, "tool_namespace": "agents"}
    assert config["profiles"]["custom"]["model_reasoning_effort"] == "xhigh"
    assert '# sentinel comment\n' in (home / "config.toml").read_text()
    assert '"xhigh" # nested sentinel\n' in (home / "config.toml").read_text()
    expected = {
        "astra_advisor_high": ("gpt-6.3-astra", "high", "read-only"),
        "astra_coder_high": ("gpt-6.3-astra", "high", "workspace-write"),
        "terra_coder_high": ("gpt-6.1-terra", "high", "workspace-write"),
        "sol_advisor_high": (CURRENT_SOL, "high", "read-only"),
        "sol_coder_high": (CURRENT_SOL, "high", "workspace-write"),
        "sol_red_team_high": (CURRENT_SOL, "high", "read-only"),
        "sol_ukrainian_content_high": (CURRENT_SOL, "high", "workspace-write"),
        "luna_coder_high": ("gpt-6-luna", "high", "workspace-write"),
        "luna_explorer_high": ("gpt-6-luna", "high", "read-only"),
        "luna_explorer_medium": ("gpt-6-luna", "medium", "read-only"),
    }
    assert {path.stem for path in (home / "agents").glob("*.toml")} == expected.keys()
    for name, role in expected.items():
        profile = tomllib.loads((home / f"agents/{name}.toml").read_text())
        assert profile["name"] == name
        assert tuple(profile[k] for k in ("model", "model_reasoning_effort", "sandbox_mode")) == role
    before = snapshot(home)
    for args in (cli, [*cli, "--check"]):
        assert "status: matched" in subprocess.run(
            args, capture_output=True, text=True, check=True, timeout=60
        ).stdout
        assert snapshot(home) == before


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"], ids=["NEL", "LS", "PS"])
def test_merge_config_keeps_unicode_separators_inside_strings(separator):
    # #9556: TOML lines end at LF/CRLF; separators inside a basic string are value text.
    data = (
        f'model = "old{separator}value"\r\n'
        f'note = "x{separator}model = \\"forged\\""\n'
        "[agents]\n"
        'default_subagent_model = "old"\n'
    ).encode()

    merged = deployer.merge_config(data)

    parsed = tomllib.loads(merged.decode())
    assert parsed["model"] == deployer.approved_config()["model"]
    assert parsed["note"] == f'x{separator}model = "forged"'
    assert parsed["agents"] == deployer.approved_config()["agents"]
    assert merged.count(b"\r\n") == 1


def test_approved_settings_follow_the_configuration_override(source, monkeypatch):
    """Defect class: literals in the deployer keep approving the packaged models after an operator changes them."""
    overrides = source.parent / "overrides"
    overrides.mkdir(mode=0o755)
    override = overrides / "agent_defaults.yaml"
    override.write_text(
        "codex_home:\n  config:\n    model: gpt-6.2-sol\n  profiles:\n    terra_coder_high:\n      effort: medium\n"
    )
    override.chmod(0o644)
    monkeypatch.setenv("LU_CONFIG_DIR", str(overrides))
    home = source.parent / "home"

    with pytest.raises(deployer.DeployError, match="four approved settings"):
        deployer.deploy(source, home)
    config = source / "config.toml"
    config.write_text(config.read_text().replace('model = "gpt-6.1-terra"', 'model = "gpt-6.2-sol"', 1))
    with pytest.raises(deployer.DeployError, match="approved model, effort, and sandbox"):
        deployer.deploy(source, home)
    profile = source / "agents/terra_coder_high.toml"
    profile.write_text(profile.read_text().replace('model_reasoning_effort = "high"', 'model_reasoning_effort = "medium"'))

    assert deployer.deploy(source, home) == 0
    assert tomllib.loads((home / "config.toml").read_text())["model"] == "gpt-6.2-sol"


def test_an_override_cannot_approve_a_superseded_profile(source, monkeypatch):
    """Defect class: a configured role installs a retired profile that the deployer's next check rejects."""
    name = deployer.SUPERSEDED_PROFILES[0]
    overrides = source.parent / "overrides"
    overrides.mkdir(mode=0o755)
    override = overrides / "agent_defaults.yaml"
    override.write_text(
        f"codex_home:\n  profiles:\n    {name}: {{model: gpt-6-luna, effort: high, sandbox: read-only}}\n"
    )
    override.chmod(0o644)
    monkeypatch.setenv("LU_CONFIG_DIR", str(overrides))
    luna = (source / "agents/luna_explorer_high.toml").read_text()
    (source / f"agents/{name}.toml").write_text(luna.replace("luna_explorer_high", name))
    home = source.parent / "home"

    with pytest.raises(deployer.DeployError, match="approved role name"):
        deployer.deploy(source, home)
    assert not home.exists()
