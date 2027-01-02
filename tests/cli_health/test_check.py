"""Unit tests for lu_machinery.cli_health using fake CLIs on PATH (no network)."""

from __future__ import annotations

import json
import logging
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from lu_machinery.cli_health.check import check_all, load_cli_specs, render_prometheus


def _write_fake_cli(bin_dir: Path, name: str, script_body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + script_body, encoding="utf-8")
    path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _write_config(tmp_path: Path, clis: list[dict[str, Any]]) -> Path:
    cfg = tmp_path / "cli_health.yaml"
    cfg.write_text(yaml.safe_dump({"clis": clis}, sort_keys=False), encoding="utf-8")
    return cfg


def _no_network(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("unit tests must not perform network requests")


def test_behind_cli_flagged(tmp_path: Path) -> None:
    """Defect class: behind CLI misreported as current or config-added CLI ignored."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_cli(
        bin_dir,
        "fake-older",
        'case "$1" in\n'
        '  --version) echo "fake-older 1.2.3" ;;\n'
        '  latest) echo "1.3.0" ;;\n'
        '  status) echo \'{"loggedIn": true}\' ;;\n'
        "esac\n",
    )
    _write_fake_cli(
        bin_dir,
        "fake-current",
        'case "$1" in\n'
        '  --version) echo "fake-current 2.0.0" ;;\n'
        '  latest) echo "2.0.0" ;;\n'
        "esac\n",
    )
    config = _write_config(
        tmp_path,
        [
            {
                "cli": "fake-older",
                "version_argv": ["fake-older", "--version"],
                "latest": {"kind": "command", "argv": ["fake-older", "latest"]},
                "auth": {
                    "kind": "command",
                    "argv": ["fake-older", "status"],
                    "parser": "json_bool",
                    "field": "loggedIn",
                },
            },
            {
                "cli": "fake-current",
                "version_argv": ["fake-current", "--version"],
                "latest": {"kind": "command", "argv": ["fake-current", "latest"]},
                "auth": {"kind": "none"},
            },
        ],
    )
    specs = load_cli_specs(config)
    assert {"agy", "claude", "codex", "codexbar", "cursor-agent", "grok", "opencode"}.issubset(
        {spec.cli for spec in load_cli_specs()}
    )
    report = check_all(specs, env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}, opener=_no_network)
    by_cli = {row["cli"]: row for row in report["clis"]}

    assert by_cli["fake-older"]["installed"] == "1.2.3"
    assert by_cli["fake-older"]["latest"] == "1.3.0"
    assert by_cli["fake-older"]["behind"] == 1
    assert by_cli["fake-older"]["signed_in"] == 1
    assert by_cli["fake-older"]["check_ok"] == 1

    assert by_cli["fake-current"]["behind"] == 0
    assert by_cli["fake-current"]["signed_in"] == "unknown"
    assert by_cli["fake-current"]["check_ok"] == 1

    prom = render_prometheus(report, now_timestamp=1_700_000_000)
    assert 'lu_cli_health_behind{cli="fake-older"} 1.0' in prom
    assert 'lu_cli_health_behind{cli="fake-current"} 0.0' in prom
    assert 'lu_cli_health_signed_in{cli="fake-older"} 1.0' in prom
    assert 'lu_cli_health_signed_in{cli="fake-current"}' not in prom


def test_signed_out_cli_flagged(tmp_path: Path) -> None:
    """Defect class: signed-out CLI silently passes or hides unauthenticated status."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_cli(
        bin_dir,
        "fake-signedout",
        'case "$1" in\n'
        '  --version) echo "2026.11.19-abc1234" ;;\n'
        '  latest) echo "2026.11.19-abc1234" ;;\n'
        '  status) echo \'{"status": "unauthenticated", "isAuthenticated": false}\'; exit 1 ;;\n'
        "esac\n",
    )
    config = _write_config(
        tmp_path,
        [
            {
                "cli": "fake-signedout",
                "version_argv": ["fake-signedout", "--version"],
                "latest": {"kind": "command", "argv": ["fake-signedout", "latest"]},
                "auth": {
                    "kind": "command",
                    "argv": ["fake-signedout", "status"],
                    "parser": "json_bool",
                    "field": "isAuthenticated",
                    "allow_nonzero_false": True,
                },
            }
        ],
    )
    report = check_all(
        load_cli_specs(config),
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        opener=_no_network,
    )
    row = report["clis"][0]
    assert row["cli"] == "fake-signedout"
    assert row["behind"] == 0
    assert row["signed_in"] == 0
    assert row["check_ok"] == 1

    prom = render_prometheus(report, now_timestamp=1_700_000_000)
    assert 'lu_cli_health_signed_in{cli="fake-signedout"} 0.0' in prom
    assert 'lu_cli_health_check_ok{cli="fake-signedout"} 1.0' in prom


def test_version_failure_not_reported_current(tmp_path: Path) -> None:
    """Defect class: failing version command falsely reported as behind 0 / current."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_cli(
        bin_dir,
        "fake-broken",
        'case "$1" in\n'
        '  --version) echo "fatal: binary broken" >&2; exit 2 ;;\n'
        '  latest) echo "3.4.5" ;;\n'
        "esac\n",
    )
    config = _write_config(
        tmp_path,
        [
            {
                "cli": "fake-broken",
                "version_argv": ["fake-broken", "--version"],
                "latest": {"kind": "command", "argv": ["fake-broken", "latest"]},
                "auth": {"kind": "none"},
            }
        ],
    )
    report = check_all(
        load_cli_specs(config),
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        opener=_no_network,
    )
    row = report["clis"][0]
    assert row["installed"] == "unknown"
    assert row["latest"] == "3.4.5"
    assert row["check_ok"] == 0
    assert row["behind"] != 0
    assert row["behind"] == "unknown"

    prom = render_prometheus(report, now_timestamp=1_700_000_000)
    assert 'lu_cli_health_check_ok{cli="fake-broken"} 0.0' in prom
    assert 'lu_cli_health_behind{cli="fake-broken"}' not in prom


def test_token_never_emitted(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Defect class: token or credential value from a status file leaks into JSON, metrics, or logs."""
    planted_token = "planted-sentinel-token-value-never-emit-987654321"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_cli(
        bin_dir,
        "fake-statusfile",
        'case "$1" in\n'
        '  --version) echo "1.0.0" ;;\n'
        '  latest) echo "1.0.0" ;;\n'
        "esac\n",
    )
    status_file = tmp_path / "status.json"
    status_file.write_text(
        json.dumps(
            {
                "loggedIn": True,
                "accessToken": planted_token,
                "refreshToken": planted_token,
                "email": "redacted@example.invalid",
            }
        ),
        encoding="utf-8",
    )
    config = _write_config(
        tmp_path,
        [
            {
                "cli": "fake-statusfile",
                "version_argv": ["fake-statusfile", "--version"],
                "latest": {"kind": "command", "argv": ["fake-statusfile", "latest"]},
                "auth": {
                    "kind": "status_file",
                    "path": "$HOME/status.json",
                    "field": "loggedIn",
                },
            }
        ],
    )
    with caplog.at_level(logging.DEBUG, logger="lu_machinery.cli_health"):
        report = check_all(
            load_cli_specs(config),
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
            opener=_no_network,
        )
    json_output = json.dumps(report)
    prom_output = render_prometheus(report, now_timestamp=1_700_000_000)
    log_output = "\n".join(record.getMessage() for record in caplog.records)

    assert report["clis"][0]["signed_in"] == 1
    assert report["clis"][0]["check_ok"] == 1
    assert planted_token not in json_output
    assert planted_token not in prom_output
    assert planted_token not in log_output
    assert "redacted@example.invalid" not in json_output
    assert "redacted@example.invalid" not in prom_output
    assert "redacted@example.invalid" not in log_output


LEGACY_CURSOR = "2026.12.01-2cce722"
UNIFIED = "grok 2.0.6 (945b2101f8a1, public 1.0.97) [unified]"
LEGACY_GROK = "grok 1.0.97 (945b2101f8a1) [stable]"


@pytest.mark.parametrize(
    ("banner", "channel", "installed", "behind", "version_reason"),
    [
        (LEGACY_CURSOR, "unknown", "unknown", "unknown", "unknown_build"),
        (UNIFIED, "unified", "2.0.6", 0, "ok"),
        ("grok 2.0.5 (945b2101f8a1) [unified]", "unified", "2.0.5", 1, "ok"),
        ("grok 2.0.6 (945b2101f8a1) [unified-alpha]", "unknown", "unknown", "unknown", "unknown_build"),
        (LEGACY_GROK, "unknown", "unknown", "unknown", "unknown_build"),
        ("cursor-agent 2026.12.01", "unknown", "unknown", "unknown", "unknown_build"),
        (f"{UNIFIED}\nextra", "unknown", "unknown", "unknown", "unknown_build"),
    ],
)
def test_channel_banner_selects_its_own_release_source(
    tmp_path: Path, banner: str, channel: str, installed: str, behind: object, version_reason: str
) -> None:
    """Defect class (#1777): only the unified Grok Build 2.x banner selects a release source; legacy 1.x, legacy Cursor,
    and unknown banners fail closed as unknown_build."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_cli(
        bin_dir,
        "cursor-agent",
        'case "$1" in\n'
        f"  --version) printf '%s\\n' '{banner}' ;;\n"
        "  unified-latest) echo 2.0.6 ;;\n"
        "esac\n",
    )
    config = _write_config(
        tmp_path,
        [
            {
                "cli": "cursor-agent",
                "version_argv": ["cursor-agent", "--version"],
                "channels": [
                    {
                        "name": name,
                        "version_pattern": pattern,
                        "latest": {"kind": "command", "argv": ["cursor-agent", f"{name}-latest"]},
                    }
                    for name, pattern in (
                        (spec.name, spec.version_pattern)
                        for spec in {s.cli: s for s in load_cli_specs()}["cursor-agent"].channels
                    )
                ],
                "auth": {"kind": "none"},
            }
        ],
    )
    report = check_all(load_cli_specs(config), env={"PATH": f"{bin_dir}:/usr/bin:/bin"}, opener=_no_network)
    (row,) = report["clis"]
    assert (row["channel"], row["installed"], row["behind"], row["version_reason"]) == (
        channel, installed, behind, version_reason)
    assert row["check_ok"] == (1 if behind in (0, 1) else 0)
    if channel == "unknown":
        assert (row["latest"], row["latest_reason"]) == ("unknown", "unknown_build")


def test_default_channels_tell_every_known_banner_apart() -> None:
    """Defect class (#1777): shipped channel patterns admit only unified Grok Build 2.x on both grok and cursor-agent."""
    import re

    specs = {spec.cli: spec for spec in load_cli_specs()}
    selected = {
        (cli, banner): [c.name for c in specs[cli].channels if re.fullmatch(c.version_pattern, banner)]
        for cli in ("cursor-agent", "grok")
        for banner in (LEGACY_CURSOR, UNIFIED, LEGACY_GROK, "grok 1.0.97 (945b2101f8a1)",
                       "grok 2.0.6 (945b2101f8a1) [stable]")
    }
    assert selected == {
        ("cursor-agent", LEGACY_CURSOR): [], ("cursor-agent", UNIFIED): ["unified"],
        ("cursor-agent", LEGACY_GROK): [], ("cursor-agent", "grok 1.0.97 (945b2101f8a1)"): [],
        ("grok", LEGACY_CURSOR): [], ("grok", UNIFIED): ["unified"],
        ("grok", LEGACY_GROK): [], ("grok", "grok 1.0.97 (945b2101f8a1)"): [],
        ("cursor-agent", "grok 2.0.6 (945b2101f8a1) [stable]"): [], ("grok", "grok 2.0.6 (945b2101f8a1) [stable]"): [],
    }
    assert {c.name: c.latest.target for c in specs["cursor-agent"].channels} == {
        "unified": "https://x.ai/cli/unified/latest"}
    assert {c.name: c.latest.target for c in specs["grok"].channels} == {
        "unified": "https://x.ai/cli/unified/latest"}


@pytest.mark.parametrize(
    "entry",
    [
        {"latest": {"kind": "none"}, "channels": [{"name": "a", "version_pattern": "(x)", "latest": {"kind": "none"}}]},
        {"channels": []},
        {"channels": [{"name": "a", "version_pattern": "x", "latest": {"kind": "none"}}]},
        {"channels": [{"name": "a", "version_pattern": "(x)", "latest": {"kind": "none"}},
                      {"name": "a", "version_pattern": "(y)", "latest": {"kind": "none"}}]},
        {"channels": [{"name": "unknown", "version_pattern": "(x)", "latest": {"kind": "none"}}]},
    ],
)
def test_malformed_channels_are_refused(tmp_path: Path, entry: dict[str, Any]) -> None:
    """Defect class (#1777): a channel list that cannot select exactly one build loads and reports a version."""
    from lu_machinery.cli_health.check import CliHealthConfigError

    config = _write_config(tmp_path, [{"cli": "x", "version_argv": ["x", "--version"], **entry}])
    with pytest.raises(CliHealthConfigError):
        load_cli_specs(config)


def test_cli_health_grok_build_2_x_names_app_version_cursor_sign_in_and_rejects_legacy(tmp_path: Path) -> None:
    """Defect class (AC-03 / Grok Build 2.0.31): health check still admits legacy 1.x/Cursor builds, omits app/auth_provider, or leaks status userInfo."""
    fixture = Path(__file__).resolve().parents[1] / "agent_runtime" / "fixtures" / "grok" / "status_authenticated_2_0_31.json"
    status_json = fixture.read_text(encoding="utf-8")
    specs = {spec.cli: spec for spec in load_cli_specs()}
    for cli in ("grok", "cursor-agent"):
        spec = specs[cli]
        assert [c.name for c in spec.channels] == ["unified"]
        assert spec.app == "Grok Build"
        assert spec.auth.provider == "cursor"
        assert spec.auth.argv == (cli, "status", "--format", "json")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for cli in ("grok", "cursor-agent"):
        _write_fake_cli(
            bin_dir,
            cli,
            'case "$1" in\n'
            "  --version) printf '%s\\n' 'grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]' ;;\n"
            f"  status) cat <<'EOF'\n{status_json}EOF\n;;\n"
            "esac\n",
        )

    def fake_latest(request, *, timeout: float):
        import io

        del request, timeout
        return io.BytesIO(b"2.0.31\n")

    report = check_all(
        [specs["grok"], specs["cursor-agent"]],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        opener=fake_latest,
    )
    rendered = json.dumps(report)
    assert "redacted@example.invalid" not in rendered
    assert "Redacted" not in rendered
    for row in report["clis"]:
        assert (row["app"], row["installed"], row["latest"], row["signed_in"], row["auth_provider"], row["check_ok"]) == (
            "Grok Build", "2.0.31", "2.0.31", 1, "cursor", 1,
        )

