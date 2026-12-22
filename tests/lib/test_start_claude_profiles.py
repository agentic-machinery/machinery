"""Native Claude adapter profile and route-isolation regression tests."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.review.model_catalog import load_model_catalog
from tests.helpers import configured_claude, current_sol
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.launcher_sandbox import launcher_toolchain_path
from tests.lib.test_launcher_contract import (
    _core_driver_exit_fixture,
    run_launcher,
)
from tests.rules_core_view import _build_view

CURRENT_SOL = current_sol()
DRIVER = configured_claude("driver")
INTERACTIVE = configured_claude("interactive")

pytestmark = [pytest.mark.usefixtures("configured_roots"), pytest.mark.usefixtures("hermetic_monitor")]


def _stub_claude(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary = bin_dir / "claude"
    binary.write_text(
        "#!/usr/bin/env bash\n"
        "printf 'base=%s\\n' \"${ANTHROPIC_BASE_URL:-unset}\"\n"
        "printf 'max=%s\\n' \"${CLAUDE_CODE_MAX_CONTEXT_TOKENS:-unset}\"\n"
        "printf 'compact=%s\\n' \"${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-unset}\"\n"
        "printf 'disabled=%s\\n' \"${DISABLE_AUTO_COMPACT:-unset}\"\n"
        "printf 'profile=%s\\n' \"${LEARN_UKRAINIAN_PROFILE_ID:-unset}\"\n"
        "printf 'advisor_disabled=%s\\n' \"${CLAUDE_CODE_DISABLE_ADVISOR_TOOL:-unset}\"\n"
        "printf 'args=%s\\n' \"$*\"\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return bin_dir


def test_claude_interactive_pins_opus_unless_explicit() -> None:
    """#2643 defect class: an omitted model lets a resumed session or saved setting start retired Sonnet."""
    default = run_launcher("start-claude.sh")
    fable = run_launcher("start-claude.sh", "--model", "fable")
    assert default.returncode == 0
    assert fable.returncode == 2
    assert f"would exec claude --model {INTERACTIVE} " in default.stdout
    assert "--effort" not in default.stdout
    assert "would exec claude " in default.stdout
    assert "is retired in the model catalog" in fable.stderr
    fable52 = run_launcher("start-claude.sh", "--model", "claude-fable-5-2")
    assert fable52.returncode == 2, fable52.stderr
    assert "is retired in the model catalog" in fable52.stderr


def test_claude_interactive_injects_effort_when_explicit() -> None:
    result = run_launcher("start-claude.sh", "--effort", "high")
    assert result.returncode == 0, result.stderr
    assert f"would exec claude --model {INTERACTIVE} --effort high" in result.stdout

    both = run_launcher("start-claude.sh", "--model", "claude-opus-5-5", "--effort", "xhigh")
    assert both.returncode == 0, both.stderr
    assert "would exec claude --model claude-opus-5-5 --effort xhigh" in both.stdout


@pytest.mark.parametrize("model", ("not-certified", CURRENT_SOL))
def test_claude_rejects_models_outside_native_profile(model: str) -> None:
    result = run_launcher("start-claude.sh", "--model", model)
    assert result.returncode == 2
    assert "profile" in result.stderr


def test_certified_claude_driver_models_are_revalidated() -> None:
    for model in ("claude-opus-5-5", "opus"):
        result = run_launcher("start-claude-driver.sh", "--epic", "devops", "--model", model)
        assert result.returncode == 0, result.stderr
        assert "would claim lease" in result.stdout
    untrusted = run_launcher("start-claude-driver.sh", "--epic", "devops", "--model", "claude-haiku-5")
    assert untrusted.returncode == 4


def test_cto_explicit_opus_epics_uses_native_profile() -> None:
    result = run_launcher("start-claude-cto.sh", "--epic", "epics", "--model", "opus")
    assert result.returncode == 0, result.stderr
    assert "credential_source=claude-cli" in result.stdout
    assert "would exec claude --model claude-opus-5-5\\[1m\\] --effort high" in result.stdout
    assert "slot=claude-epics" in result.stdout


@pytest.mark.parametrize("alias", ["fable-5", "opus-5"])
@pytest.mark.parametrize("script", ["start-claude.sh", "start-claude-driver.sh"])
def test_versioned_retired_claude_alias_is_refused(alias, script) -> None:
    args = ("--epic", "devops") if script == "start-claude-driver.sh" else ()
    result = run_launcher(script, *args, "--model", alias)
    assert result.returncode != 0
    assert "is retired in the model catalog" in result.stderr
    assert "would claim lease" not in result.stdout
    assert "would exec claude" not in result.stdout


@pytest.mark.parametrize(
    "model", [model_id for model_id, entry in load_model_catalog()["models"].items() if entry["lifecycle"] == "retired"]
)
@pytest.mark.parametrize("suffix", ["", "[1m]"])
@pytest.mark.parametrize("via_env", [False, True])
def test_interactive_launcher_refuses_every_retired_catalog_id(model, suffix, via_env) -> None:
    pin = model + suffix
    result = run_launcher(
        "start-claude.sh",
        *(() if via_env else ("--model", pin)),
        env={"LAUNCHER_MODEL": pin} if via_env else {},
    )
    assert result.returncode == 2
    assert "is retired in the model catalog" in result.stderr
    assert "would exec claude" not in result.stdout


def test_claude_seat_launchers_follow_the_configured_model(tmp_path: Path) -> None:
    """Defect class: hardcoded model pin. Each entry point starts on its seat's configured value.

    The CTO launcher needs its workspace: see test_start_cto_wrappers.
    """
    data = json.loads(machinery_path("config/driver_lanes.json").read_text(encoding="utf-8"))
    # Launchable models, each different from the packaged default of its seat.
    models = {**data["claude_models"], "driver": "claude-opus-5-6", "interactive": "claude-opus-5-5"}
    assert all(data["claude_models"][seat] != model for seat, model in models.items() if seat != "cto")
    view = _build_view(tmp_path / "view", {
        ("lu_machinery", "config", "driver_lanes.json"): json.dumps({**data, "claude_models": models}),
        ("lu_machinery", "lib", "claude_weekly_used.py"): "print('0')\n",
    })
    for name, args, seat in (
        ("start-claude.sh", (), "interactive"),
        ("start-claude-driver.sh", ("--epic", "devops"), "driver"),
        ("lu_machinery/start-kube-dojo-driver.sh", (), "driver"),
    ):
        result = run_launcher(name, *args, root=view)
        assert result.returncode == 0, (name, result.stderr)
        assert f"would exec claude --model {models[seat]} " in result.stdout, name


def test_unreadable_model_configuration_refuses_the_launch(tmp_path: Path) -> None:
    """Defect class: a launcher that falls back to a built-in model when the configuration is broken."""
    view = _build_view(tmp_path / "view", {("lu_machinery", "config", "driver_lanes.json"): "{}"})
    result = run_launcher("start-claude-driver.sh", "--epic", "devops", root=view)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "invalid lane data" in result.stderr
    assert "would exec" not in result.stdout


def test_claude_driver_default_seat_runs_the_configured_model_at_high() -> None:
    """#2643: the seat default, the configured model at high, is what launches."""
    result = run_launcher("start-claude-driver.sh", "--epic", "devops")
    assert result.returncode == 0, result.stderr
    assert f"would exec claude --model {DRIVER} --effort high" in result.stdout


@pytest.mark.parametrize("inherited", ["", "0", "1"])
def test_claude_driver_disables_advisor_in_provider_environment(tmp_path: Path, inherited: str) -> None:
    launcher, _, closed, _ = _core_driver_exit_fixture(tmp_path, provider_body="exit 0")
    # Keep the real entrypoint, core and native adapter; only the fixture's
    # scope, lease and continuity services are fake. No provider call is made.
    shutil.copy2(machinery_path("launchers/claude.sh"), launcher.parent / "lu_machinery/launchers/claude.sh")
    shutil.copy2(
        machinery_path("config/context_profiles.yaml"), launcher.parent / "lu_machinery/config/context_profiles.yaml"
    )
    bin_dir = _stub_claude(tmp_path)
    env = {
        "PATH": f"{bin_dir}:{launcher_toolchain_path()}",
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": inherited,
    }
    result = run_launcher(
        "start-claude-driver.sh",
        "--epic",
        "devops",
        env=env,
        dry_run=False,
        root=launcher.parent,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "advisor_disabled=1" in result.stdout
    assert closed.is_file()


def test_driver_and_interactive_dont_override_provider_auto_compaction(tmp_path: Path) -> None:
    """Catch compact window overrides and driver prompts that reinstate the recall gate."""
    launcher, _, closed, _ = _core_driver_exit_fixture(tmp_path, provider_body="exit 0")
    shutil.copy2(machinery_path("launchers/claude.sh"), launcher.parent / "lu_machinery/launchers/claude.sh")
    shutil.copy2(
        machinery_path("config/context_profiles.yaml"), launcher.parent / "lu_machinery/config/context_profiles.yaml"
    )
    bin_dir = _stub_claude(tmp_path)
    env = {"PATH": f"{bin_dir}:{launcher_toolchain_path()}", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "122", "DISABLE_AUTO_COMPACT": "1"}

    driver = run_launcher("start-claude-driver.sh", "--epic", "devops", env=env, dry_run=False, root=launcher.parent)
    assert driver.returncode == 0, driver.stdout + driver.stderr
    assert "compact=unset\n" in driver.stdout
    assert "disabled=unset\n" in driver.stdout
    assert "After any compaction or doubt, first repeat lu-driver-state render" in driver.stdout
    assert "BEFORE any state reads" not in driver.stdout
    assert "mint the ten" not in driver.stdout.lower() and "recall" not in driver.stdout.lower()
    assert closed.is_file()

    interactive = run_launcher("start-claude.sh", env=env, dry_run=False)
    assert interactive.returncode == 0, interactive.stdout + interactive.stderr
    assert "compact=unset\n" in interactive.stdout
    assert "disabled=unset\n" in interactive.stdout


@pytest.mark.parametrize("inherited", ["", "0", "1"])
def test_claude_interactive_preserves_advisor_switch(tmp_path: Path, inherited: str) -> None:
    bin_dir = _stub_claude(tmp_path)
    result = run_launcher(
        "start-claude.sh",
        env={
            "PATH": f"{bin_dir}:{launcher_toolchain_path()}",
            "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": inherited,
        },
        dry_run=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"advisor_disabled={inherited or 'unset'}\n" in result.stdout


def test_claude_driver_default_yields_to_launcher_env() -> None:
    result = run_launcher(
        "start-claude-driver.sh",
        "--epic",
        "devops",
        env={"LAUNCHER_MODEL": "claude-opus-5-5", "LAUNCHER_EFFORT": "medium"},
    )
    assert result.returncode == 0, result.stderr
    assert "would exec claude --model claude-opus-5-5 --effort medium" in result.stdout

    # C-4965: explicit environment pins must respect catalog retirement.
    pinned = run_launcher(
        "start-claude-driver.sh",
        "--epic",
        "devops",
        env={"LAUNCHER_MODEL": "claude-fable-5-2", "LAUNCHER_EFFORT": "medium"},
    )
    assert pinned.returncode == 2, pinned.stderr
    assert "is retired in the model catalog" in pinned.stderr


@pytest.mark.parametrize(
    "argv",
    (
        ("--effort", "xhigh", "--epic", "devops"),
        ("--effort=xhigh", "--epic", "devops"),
        ("--epic", "devops", "--effort", "xhigh"),
    ),
)
def test_claude_driver_accepts_effort_before_or_after_epic(argv: tuple[str, ...]) -> None:
    result = run_launcher("start-claude-driver.sh", *argv)
    assert result.returncode == 0, result.stderr
    assert f"would exec claude --model {DRIVER} --effort xhigh" in result.stdout


def test_claude_rejects_unknown_effort() -> None:
    result = run_launcher("start-claude.sh", "--effort", "ludicrous")
    assert result.returncode == 2
    assert "effort" in result.stderr.lower()


def test_native_claude_clears_foreign_route_and_capacity_overrides(tmp_path: Path) -> None:
    bin_dir = _stub_claude(tmp_path)
    result = run_launcher(
        "start-claude.sh",
        env={
            "PATH": f"{bin_dir}:{launcher_toolchain_path()}",
            "ANTHROPIC_BASE_URL": "https://foreign.invalid",
            "ANTHROPIC_AUTH_TOKEN": "foreign-secret",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "123",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "122",
        },
        dry_run=False,
    )
    assert result.returncode == 0, result.stderr
    assert "base=unset" in result.stdout
    assert "max=unset" in result.stdout
    assert "compact=unset" in result.stdout
    assert "profile=native_claude" in result.stdout
    assert "foreign-secret" not in result.stdout + result.stderr


def test_claude_headless_and_isolated_review_do_not_inherit_seat_or_window(tmp_path, monkeypatch):
    """Parent compaction policy and seat flags must stop at every headless boundary."""
    from lu_machinery.agent_runtime.env_sanitize import build_agent_env
    from lu_machinery.review.isolation import build_reviewer_env

    parent = dict.fromkeys((
        "DISABLE_AUTO_COMPACT", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
        "SESSION_SEAT", "SESSION_EPIC", "SESSION_STREAM_HARNESS", "LU_DRIVER_STATE_FILE",
    ), "1")
    for name, value in parent.items():
        monkeypatch.setenv(name, value)
    for provider in ("claude", "acpx-claude-shadow"):
        child = build_agent_env(provider=provider, model="claude-opus-5-5")
        assert not child.keys() & parent.keys()
    isolated = build_reviewer_env(
        engine="claude", reject_root=tmp_path, source={**parent, "HOME": str(Path.home()), "PATH": "/usr/bin"},
    )
    assert not isolated.keys() & parent.keys()
