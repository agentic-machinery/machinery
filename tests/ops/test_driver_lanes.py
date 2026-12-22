"""The driver lane registry and the per-host local config (#10814)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.ops import driver_lanes as dl
from tests._host_path_guard import assert_no_host_facts
from tests.helpers import current_sol

CURRENT_SOL = current_sol()

REPO = Path(__file__).resolve().parents[2]


def test_registry_holds_the_nine_lanes_with_generic_launchers() -> None:
    registry = dl.load_registry()
    assert [lane.session for lane in registry.lanes] == [
        "infra-muse", "devops-muse", "harness", "codex-atlas", "codex-core", "practice", "open-model-data",
        "kube-dojo", "cto",
    ]
    assert [lane.session for lane in registry.lanes if lane.lead] == ["cto"]
    for lane in registry.lanes:
        if lane.launcher.startswith("lu_machinery/"):
            assert machinery_path(lane.launcher.removeprefix("lu_machinery/")).is_file()
        assert lane.target == f"={lane.session}:"
        if lane.kind == "codex":
            assert lane.path_prepend[0] == "lu_machinery/agent_runtime/shims"
    assert_no_host_facts(dl.DATA_FILE.read_text(encoding="utf-8"), dl.DATA_FILE.name)


def test_lane_models_are_active_catalog_models() -> None:
    from lu_machinery.review.model_catalog import canonical_model_id, load_model_catalog, retired_model_refusal

    catalog = load_model_catalog()
    for lane in dl.load_registry().lanes:
        assert canonical_model_id(lane.model, catalog) == lane.model, lane.session
        assert retired_model_refusal(lane.model, catalog) is None, lane.session


def test_every_claude_lane_starts_on_its_configured_model() -> None:
    """Defect class: hardcoded model pin. The configuration moves the CTO and every Claude driver, and no Codex lane."""
    data = json.loads(dl.DATA_FILE.read_text(encoding="utf-8"))
    before = {lane.session: lane.model for lane in dl.parse_registry(data).lanes}
    models = {"cto": "claude-fixture-9", "driver": "claude-fixture-8", "interactive": "claude-fixture-7"}
    registry = dl.parse_registry({**data, "claude_models": models})
    for lane in registry.lanes:
        expected = before[lane.session] if lane.kind != "claude" else models["cto" if lane.lead else "driver"]
        argv = dl.generic_argv(lane)
        assert argv[argv.index("--model") + 1] == lane.model == expected, lane.session


def test_practice_lane_uses_the_infra_claude_pattern() -> None:
    registry = dl.load_registry()
    lane = registry.by_session("practice")
    infra = registry.by_session("infra-muse")
    assert (lane.name, lane.kind, lane.epic, lane.sender) == (
        "practice", "claude", "practice", "claude-practice",
    )
    assert lane.goal == ".claude/practice-epic/DRIVER-STATE.md"
    assert (lane.launcher, lane.model, lane.effort) == (
        "start-claude-driver.sh", registry.claude_models["driver"], "high",
    )
    assert lane.account_env == infra.account_env == ("CLAUDE_CONFIG_DIR",)
    assert lane.provider_args == infra.provider_args == ("--dangerously-skip-permissions",)
    assert lane.kick == infra.kick.replace("Infra", "Practice").replace("infra", "practice")
    assert dl.generic_argv(lane) == (
        "./start-claude-driver.sh", "--epic", "practice", "--model", registry.claude_models["driver"],
        "--effort", "high", lane.kick, "--", "--dangerously-skip-permissions",
    )
    plan = dl.launch_plan(lane, repo_root=REPO, local={})
    assert plan.env == {}  # Account choice belongs to ignored local config.


@pytest.mark.parametrize(
    ("session", "epic"), [("codex-core", "curriculum-upgrade"), ("codex-atlas", "atlas")],
)
def test_live_codex_lanes_are_registered_under_their_tmux_sessions(session: str, epic: str) -> None:
    """#12567: the guard and the boot relaunch address the sessions the Codex lanes run in."""
    lane = dl.load_registry().by_session(session)
    assert (lane.kind, lane.epic, lane.sender) == ("codex", epic, session)
    assert lane.goal == f".claude/{epic}-epic/DRIVER-STATE.md"
    assert dl.generic_argv(lane) == (
        "./start-codex-driver.sh", "--epic", epic, "--model", CURRENT_SOL, "--effort", "high",
    )
    assert lane.account_env == ("CODEX_HOME",)


def test_codex_lane_sender_is_the_launcher_rollover_slot() -> None:
    """The guard reads a Codex lane's DB handoff by its sender, which must be the launcher's slot."""
    for lane in dl.load_registry().lanes:
        if lane.kind != "codex":
            continue
        slot = subprocess.run(
            ["bash", "-c", 'source "$1" && handoff_identity_for_codex_epic "$2"', "slot",
             str(machinery_path("lib/handoff_identity.sh")), lane.epic],
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout.strip()
        assert lane.sender == slot, lane.session


def test_generic_command_is_repo_relative() -> None:
    lane = dl.load_registry().by_session("harness")
    argv = dl.generic_argv(lane)
    assert argv[:4] == ("./start-codex-driver.sh", "--epic", "monitor", "--model")
    assert argv[-2:] == ("--effort", lane.effort)
    claude = dl.generic_argv(dl.load_registry().by_session("infra-muse"))
    assert claude[-2:] == ("--", "--dangerously-skip-permissions")


def test_local_wrapper_and_env_override_the_generic_launch(tmp_path: Path) -> None:
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"lanes": {"infra-muse": {"wrapper": "lane-wrapper-infra", "env": {"CLAUDE_CONFIG_DIR": "x"}}}}))
    local.chmod(0o600)
    overrides = dl.load_local_config(local)
    plan = dl.launch_plan(dl.load_registry().by_session("infra-muse"), repo_root=tmp_path, local=overrides)
    assert plan.command == "lane-wrapper-infra" and plan.wrapper
    assert plan.env == {"CLAUDE_CONFIG_DIR": "x"}
    assert plan.describe()["env_keys"] == ["CLAUDE_CONFIG_DIR"]
    assert "x" not in json.dumps(plan.describe()["env_keys"])


@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_writable_local_config_is_refused(tmp_path: Path, mode: int) -> None:
    local = tmp_path / "local.json"
    local.write_text("{}")
    local.chmod(mode)
    with pytest.raises(dl.LaneConfigError, match="writable"):
        dl.load_local_config(local)


def test_symlinked_local_config_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("{}")
    real.chmod(0o600)
    link = tmp_path / "local.json"
    link.symlink_to(real)
    with pytest.raises(dl.LaneConfigError, match="symlink"):
        dl.load_local_config(link)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["lanes"][0].update(session="%7"), "plain tmux session"),
        (lambda d: d["lanes"][0].update(launcher="/abs/start.sh"), "repo-relative"),
        (lambda d: d["lanes"][1].update(session="infra-muse"), "duplicate"),
        (lambda d: d["lanes"][0].update(kind="gemini"), "kind"),
        (lambda d: d.update(claude_handoff_pct=0), "claude_handoff_pct"),
        (lambda d: d.pop("claude_models"), "claude_models"),
        (lambda d: d["claude_models"].pop("driver"), "claude_models"),
        (lambda d: d["claude_models"].update(cto="two words"), "claude_models"),
        (lambda d: d["lanes"][0].update(model="claude-fixture-9"), "claude_models"),
    ],
)
def test_invalid_lane_data_is_rejected(mutate, message: str) -> None:
    data = json.loads(dl.DATA_FILE.read_text(encoding="utf-8"))
    mutate(data)
    with pytest.raises(dl.LaneConfigError, match=message):
        dl.parse_registry(data)


@pytest.mark.parametrize("style", ["file", "module"])
def test_cli_prints_the_registry_both_ways(style: str) -> None:
    argv = [str(machinery_path("ops/driver_lanes.py"))] if style == "file" else ["-m", "lu_machinery.ops.driver_lanes"]
    result = subprocess.run(
        [sys.executable, *argv], cwd=REPO, capture_output=True, text=True, check=True, timeout=60,
        env={**os.environ, "PYTHONPATH": ""},
    )
    payload = json.loads(result.stdout)
    assert payload["settings"]["claude_handoff_pct"] == 70
    assert payload["lanes"][-1]["target"] == "=cto:"


# ---- wrappers never reach a shell (review of 69264fbb, #10814) ---------------------
def write_local(tmp_path: Path, lanes: dict) -> Path:
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"lanes": lanes}), encoding="utf-8")
    local.chmod(0o600)
    return local


@pytest.mark.parametrize(
    "wrapper",
    [
        "printf expected; printf INJECTED",
        "lane-wrapper&&touch",
        "lane-wrapper$(id)",
        "lane-wrapper`id`",
        "lane-wrapper>out",
        "lane-wrapper<in",
        "lane-wrapper|tee",
        "lane-wrapper\ntouch",
        "lane wrapper",
        "lane-wrapper\t",
        "~/lane-wrapper",
        "",
        42,
        [],
        ["lane-wrapper", "x;touch"],
        ["lane-wrapper", "$(id)"],
        ["lane-wrapper", "a b"],
        ["lane-wrapper", 7],
        ["--lane-wrapper"],
    ],
)
def test_wrapper_with_shell_syntax_is_refused_for_that_lane_only(tmp_path: Path, wrapper: object) -> None:
    overrides = dl.load_local_config(write_local(tmp_path, {
        "cto": {"wrapper": wrapper},
        "harness": {"wrapper": ["lane-wrapper-harness", "--profile=monitor"]},
    }))
    registry = dl.load_registry()
    with pytest.raises(dl.LaneConfigError, match="local lane config: cto: "):
        dl.launch_plan(registry.by_session("cto"), repo_root=tmp_path, local=overrides)
    plan = dl.launch_plan(registry.by_session("harness"), repo_root=tmp_path, local=overrides)
    assert plan.argv == ("lane-wrapper-harness", "--profile=monitor") and plan.wrapper


@pytest.mark.parametrize(
    ("wrapper", "argv"),
    [
        ("/opt/lanes/cto-wrapper.sh", ("/opt/lanes/cto-wrapper.sh",)),
        (["lane-wrapper", "--dir", "a/b.c", "--n=2"], ("lane-wrapper", "--dir", "a/b.c", "--n=2")),
    ],
)
def test_wrapper_path_or_word_list_becomes_the_launcher_argv(tmp_path: Path, wrapper: object, argv: tuple) -> None:
    overrides = dl.load_local_config(write_local(tmp_path, {"cto": {"wrapper": wrapper}}))
    plan = dl.launch_plan(dl.load_registry().by_session("cto"), repo_root=tmp_path, local=overrides)
    assert plan.argv == argv
    assert plan.pane_argv() == ["bash", "-c", dl.PANE_SCRIPT, dl.PANE_ARGV0, *argv]


def test_invalid_local_env_is_refused_for_that_lane_only(tmp_path: Path) -> None:
    overrides = dl.load_local_config(write_local(tmp_path, {"cto": {"env": {"bad key": "x"}}, "codex-atlas": "x"}))
    for session in ("cto", "codex-atlas"):
        with pytest.raises(dl.LaneConfigError, match=f"local lane config: {session}: "):
            dl.launch_plan(dl.load_registry().by_session(session), repo_root=tmp_path, local=overrides)


def test_pane_command_runs_launcher_words_without_shell_parsing(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    words = ("printf", "%s|", "expected; printf INJECTED", f"$(touch {marker})", f"`touch {marker}`", ">out", "a b\nc")
    plan = dl.LaunchPlan(session="cto", argv=words, cwd=str(tmp_path))
    result = subprocess.run(
        plan.pane_argv(), cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        check=False,
    )
    assert result.stdout == "|".join(words[2:]) + f"|\n{dl.EXIT_MARKER}0\n"
    assert not marker.exists() and not (tmp_path / "out").exists()
    assert plan.command == shlex.join(words)  # display only


def test_lane_cwd_override_needs_a_wrapper_and_an_absolute_existing_directory(tmp_path: Path) -> None:
    """Defect class: a keeper starting a lane in the wrong working directory. A lane whose session runs
    outside the checkout (a dedicated workspace) starts there only with a wrapper; anything else refuses."""
    workspace = tmp_path / "lane-workspace"
    workspace.mkdir()
    lane = dl.load_registry().by_session("kube-dojo")
    overrides = dl.load_local_config(
        write_local(tmp_path, {"kube-dojo": {"wrapper": ["lane-wrapper", "--here"], "cwd": str(workspace)}})
    )
    launch = dl.launch_plan(lane, repo_root=tmp_path / "checkout", local=overrides)
    assert launch.cwd == str(workspace)
    assert launch.argv == ("lane-wrapper", "--here")
    assert dl.launch_plan(lane, repo_root=tmp_path / "checkout", local={}).cwd == str(tmp_path / "checkout")
    for entry in ({"cwd": str(workspace)}, {"wrapper": "lane-wrapper", "cwd": "lane-workspace"},
                  {"wrapper": "lane-wrapper", "cwd": str(tmp_path / "absent")},
                  {"wrapper": "lane-wrapper", "cwd": f"{workspace}; touch x"}):
        refused = dl.load_local_config(write_local(tmp_path, {"kube-dojo": entry}))
        with pytest.raises(dl.LaneConfigError, match="local lane config: kube-dojo: "):
            dl.launch_plan(lane, repo_root=tmp_path, local=refused)
