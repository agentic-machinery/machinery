"""CTO wrappers use registered driver identity and preserve every refusal gate."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.session_streams.db import SessionStreamDatabase
from lu_machinery.session_streams.model import LeaseHolder
from lu_machinery.session_streams.store import NotFoundError, SessionStreamStore
from tests.epics_monitor_stub import epics_monitor_stub as epics_monitor_stub
from tests.epics_monitor_stub import isolated_monitor_state as isolated_monitor_state
from tests.helpers import current_sol
from tests.helpers.lane_overrides import INVENTED_MODEL, UNCERTIFIED_MODEL, override_directory, write_lanes
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import HostLayout, build_host_layout
from tests.host_context.conftest import git as fixture_git
from tests.launcher_sandbox import copy_launcher_sources, launcher_environment
from tests.lib.test_claude_cap_guard import launch_with_usage as _usage_fixture
from tests.lib.test_launcher_contract import REPO as REPO
from tests.lib.test_launcher_contract import _core_canary_failure_fixture as _core_canary_failure_fixture
from tests.lib.test_launcher_contract import run_launcher as run_launcher
from tests.lib.test_launcher_driver_scope import scope_sandbox as scope_sandbox
from tests.rules_core_view import _build_view as _build_view

CURRENT_SOL = current_sol()

WRAPPERS = ("start-claude-cto.sh", "start-codex-cto.sh")
launch_with_usage = _usage_fixture
# The epics stream id comes from the registry, so a re-rooted epic needs no test edit.
_STREAMS = yaml.safe_load((machinery_path('config/issue_streams.yaml')).read_text(encoding="utf-8"))["streams"]
EPICS_STREAM = f"epic:{_STREAMS['epics']['epics'][0]}"


@pytest.fixture(autouse=True)
def clean_selection(monkeypatch: pytest.MonkeyPatch, _launcher_parent_environment: dict[str, str]) -> None:
    for key in (
        "LAUNCHER_MODEL",
        "LAUNCHER_EFFORT",
        "LU_CLAUDE_CAP_OVERRIDE",
        "SESSION_SUPERVISOR_WAKE_DELIVERY",
        "SESSION_SUPERVISOR_WAKE_STREAM",
        "LC_DRIVER_LEASE_ENABLED",
    ):
        if key not in _launcher_parent_environment:
            monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize("case", ("default", "model", "effort", "environment", "precedence"))
def test_cto_selection_and_dry_run(name: str, case: str, launch_with_usage) -> None:
    model = "claude-opus-5-6" if name == WRAPPERS[0] else CURRENT_SOL
    alternate = "claude-fable-5-1" if name == WRAPPERS[0] else model
    args: tuple[str, ...] = ()
    env: dict[str, str] = {}
    expected_model, effort = model, "high"
    if case == "model":
        args, expected_model = ("--model", alternate), alternate
    elif case == "effort":
        args, effort = ("--effort=medium",), "medium"
    elif case == "environment":
        env, expected_model, effort = {"LAUNCHER_MODEL": alternate, "LAUNCHER_EFFORT": "medium"}, alternate, "medium"
    elif case == "precedence":
        # The current Sol offers only medium and high (models.<id>.efforts), so its CLI effort is medium.
        cli_effort = "xhigh" if name == WRAPPERS[0] else "medium"
        env = {"LAUNCHER_MODEL": "not-certified", "LAUNCHER_EFFORT": "low"}
        args, effort = ("--model=" + model, "--effort", cli_effort), cli_effort
    result = launch_with_usage("0", *args, name=name, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    command = shlex.split(
        next(line.removeprefix("would exec ") for line in result.stdout.splitlines() if line.startswith("would exec "))
    )
    assert command[command.index("--model") + 1] == expected_model
    if name == WRAPPERS[0]:
        assert command[command.index("--effort") + 1] == effort
    else:
        assert f"model_reasoning_effort={effort}" in command
    provider = "claude" if name == WRAPPERS[0] else "codex"
    assert f"stream={EPICS_STREAM} agent={provider}" in result.stdout
    assert f"slot={provider}-epics" in result.stdout
    assert ".claude/epics-epic/DRIVER-STATE.md" in result.stdout
    # The Claude CTO seat binds lane cto and the cto skill (#12496); Codex keeps drive-epic.
    binding = "cto" if name == WRAPPERS[0] else "drive-epic"
    assert f"would bind {binding} after lease" in result.stdout
    assert "LAUNCHER_DRY_RUN=1" in result.stdout
    assert not (Path(result.args[0]).parent / ".claude/epics-epic/DRIVER-STATE.md").exists()


@pytest.mark.parametrize("name", (*WRAPPERS, "start-claude-driver.sh", "start-codex-driver.sh"))
def test_epics_selector_is_registered_for_both_driver_seats(name, launch_with_usage) -> None:
    result = launch_with_usage("0", "--epic", "epics", name=name)
    assert result.returncode == 0, result.stderr
    assert f"stream={EPICS_STREAM}" in result.stdout
    assert "session epic=epics" in result.stdout


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize("args", (("--force",), ("--epic", "infra", "--force"), ("--model", "opus", "--force")))
def test_cto_force_is_refused_before_any_driver_work(name, args, launch_with_usage) -> None:
    result = launch_with_usage("0", *args, name=name)
    assert result.returncode == 2
    assert "CTO launchers reject --force" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize(
    "selector, message", (("no-such-stream", "unknown lane selector"), ("docs-knowledge", "not registered"))
)
def test_cto_unregistered_selectors_stay_refused(name, selector, message, launch_with_usage) -> None:
    result = launch_with_usage("0", "--epic", selector, name=name)
    assert result.returncode == 2, result.stderr
    assert message in result.stderr
    assert "would claim lease" not in result.stdout
    assert "would exec" not in result.stdout


def test_epics_stream_key_is_distinct_from_nested_epics_and_duplicate_keys(tmp_path: Path) -> None:
    registry = tmp_path / "issue_streams.yaml"
    valid = 'schema_version: 1\nstreams:\n  epics:\n    title: "Coordination"\n    epics: [10453]\n  infra:\n    epics: [6943]\n'
    script = 'source "$1"; _launcher_stream_anchor_epic epics'
    for suffix, code, expected in (
        ("", 0, "10453"),
        ("  epics:\n    epics: [99999]\n", 1, ""),
        ("  infra:\n    epics: [99999]\n", 1, ""),
    ):
        registry.write_text(valid + suffix)
        result = subprocess.run(
            ["bash", "-c", script, "fixture", str(machinery_path('lib/handoff_identity.sh'))],
            env={**launcher_environment(), "HANDOFF_ISSUE_STREAMS_YAML": str(registry)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == code, result.stderr
        assert result.stdout == expected


def _runtime_checkout(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    launcher, _, _ = _core_canary_failure_fixture(tmp_path)
    root = launcher.parent
    env = scope_sandbox(root, tmp_path)
    # Only preparation and provider execution are fake. Slot validation, scope
    # re-entry, common supervisor and remote lease refusals execute real code.
    (root / "lu_machinery/lib/deploy_extensions.sh").write_text("verify_agent_extensions() { :; }\n")
    for provider in ("claude", "codex"):
        (root / f"lu_machinery/launchers/{provider}.sh").write_text("""launcher_adapter_validate() { :; }
launcher_adapter_preflight() { :; }
launcher_adapter_canary() { printf 'CANARY_STARTED\\n'; return 1; }
launcher_adapter_exec() { printf 'PROVIDER_STARTED\\n'; }
""")
    # The fixture interpreter forwards the real remote supervisor against an
    # owned loopback service. No production stream or provider is contacted.
    runner = root / ".venv/bin/python"
    module = f"import sys; sys.path.insert(0, {str(REPO)!r}); from lu_machinery.session_supervisor import main; raise SystemExit(main(sys.argv[1:]))"
    runner.write_text(f"""#!/usr/bin/env bash
if [ "${{1:-}}" = -m ] && [ "${{2:-}}" = lu_machinery.session_supervisor ]; then
  shift 2
  exec {shlex.quote(sys.executable)} -c {shlex.quote(module)} "$@"
fi
exec {shlex.quote(sys.executable)} "$@"
""")
    runner.chmod(0o755)
    return root, env


@pytest.mark.parametrize(
    "name, model_args",
    ((WRAPPERS[0], ()), (WRAPPERS[1], ()), (WRAPPERS[0], ("--model", "opus"))),
)
@pytest.mark.parametrize("refusal", ("occupied", "duplicate", "identity", "slot"))
def test_cto_epics_refusal_gates_execute_without_dry_run(
    tmp_path: Path, name: str, refusal: str, model_args: tuple[str, ...]
) -> None:
    root, env = _runtime_checkout(tmp_path)
    provider = "claude" if name == WRAPPERS[0] else "codex"
    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    if refusal in {"occupied", "duplicate"}:
        store.open_session(
            stream_id=EPICS_STREAM,
            holder=LeaseHolder(
                agent=provider if refusal == "duplicate" else "grok",
                harness="claude-code" if provider == "claude" else "codex-cli",
                instance_id="existing-supervisor",
                process_id=os.getpid(),
                task_id="fixture-holder",
            ),
            lineage_id="fixture-lineage",
            ttl_seconds=900,
        )
        before = store.dump_stream(EPICS_STREAM)
        env["SESSION_INSTANCE_ID"] = "existing-supervisor" if refusal == "duplicate" else "candidate-supervisor"
    elif refusal == "identity":
        env.update(SESSION_SUPERVISOR_WAKE_DELIVERY="fixture-event", SESSION_SUPERVISOR_WAKE_STREAM="epic:6943")
    else:
        # Remove only the candidate's actual roster slot in the copied registry.
        roster = root / "lu_machinery/config/area_assignments.yaml"
        roster.write_text(roster.read_text().replace(f"      - {provider}-epics\n", ""))
    with epics_monitor_stub(store) as monitor_url:
        result = run_launcher(
            name,
            "--epic",
            "epics",
            *model_args,
            root=root,
            dry_run=False,
            env={**env, "LU_MONITOR_LOOPBACK": monitor_url},
        )
    assert result.returncode == (2 if refusal == "slot" else 1), result.stdout + result.stderr
    if refusal in {"occupied", "duplicate"}:
        assert "already has live session" in result.stderr
        assert store.dump_stream(EPICS_STREAM) == before
    elif refusal == "identity":
        assert "supervisory event stream does not match this launcher" in result.stderr
        with pytest.raises(NotFoundError, match=f"stream not found: {EPICS_STREAM}"):
            store.dump_stream(EPICS_STREAM)
    else:
        assert f"'{provider}-epics'" in result.stderr
        assert "not registered" in result.stderr
    assert "CANARY_STARTED" not in result.stdout
    assert "PROVIDER_STARTED" not in result.stdout


@pytest.mark.parametrize(
    "name, model",
    ((WRAPPERS[0], "claude-opus-5-6"), (WRAPPERS[0], "claude-opus-5-6[1m]"), (WRAPPERS[1], CURRENT_SOL)),
)
def test_scope_reentry_preserves_cto_defaults_and_explicit_opus(tmp_path: Path, name: str, model: str) -> None:
    root, env = _runtime_checkout(tmp_path)
    core = root / "lu_machinery/lib/launcher_core.sh"
    core.write_text(
        core.read_text()
        + """
launcher_load_rules_core() { printf 'REENTRY:%s|%s|%s|%s\\n' "${0##*/}" "$LC_EPIC" "$LC_MODEL" "$LC_EFFORT"; exit 0; }
"""
    )
    args = ("--model", model) if "[1m]" in model else ()
    result = run_launcher(name, *args, root=root, dry_run=False, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"REENTRY:{name}|epics|{model}|high\n" in result.stdout
    assert Path(env["FAKE_STARTS"]).read_text().splitlines() == ["start"]


def test_cto_default_model_follows_the_lane_file(tmp_path: Path) -> None:
    """#3160: a model written into the launcher keeps the seat on the old one after the lane file changes."""
    root, env = _runtime_checkout(tmp_path)
    core = root / "lu_machinery/lib/launcher_core.sh"
    core.write_text(core.read_text() + "\nlauncher_load_rules_core() { printf 'MODEL:%s\\n' \"$LC_MODEL\"; exit 0; }\n")
    lanes = root / "lu_machinery/config/driver_lanes.json"
    data = json.loads(lanes.read_text())
    next(lane for lane in data["lanes"] if lane["session"] == "cto")["model"] = "claude-fable-5-1"
    lanes.write_text(json.dumps(data))
    result = run_launcher(WRAPPERS[0], root=root, dry_run=False, env=env)
    assert "MODEL:claude-fable-5-1\n" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("selector", ("devops", "infra.devops"))
def test_lane_model_follows_the_lane_file_for_every_selector(tmp_path: Path, selector: str) -> None:
    """#3160: a selector alias read before it is resolved starts the lane on the CTO seat's model."""
    root, env = _runtime_checkout(tmp_path)
    core = root / "lu_machinery/lib/launcher_core.sh"
    core.write_text(core.read_text() + "\nlauncher_load_rules_core() { printf 'MODEL:%s\\n' \"$LC_MODEL\"; exit 0; }\n")
    lanes = root / "lu_machinery/config/driver_lanes.json"
    data = json.loads(lanes.read_text())
    next(lane for lane in data["lanes"] if lane["epic"] == "devops")["model"] = "claude-fable-5-1"
    lanes.write_text(json.dumps(data))
    result = run_launcher("start-claude-driver.sh", "--epic", selector, root=root, env=env)
    assert "MODEL:claude-fable-5-1\n" in result.stdout, result.stdout + result.stderr


_PRINT_SEAT = "\nlauncher_load_rules_core() { printf 'SEAT:%s|%s\\n' \"$LC_MODEL\" \"$LC_EFFORT\"; exit 0; }\n"


def _seat_checkout(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root, env = _runtime_checkout(tmp_path)
    core = root / "lu_machinery/lib/launcher_core.sh"
    core.write_text(core.read_text() + _PRINT_SEAT)
    return root, env


@pytest.mark.parametrize("name, args, lane, effort", (
    ("start-claude-cto.sh", (), "cto", "high"),  # The product checkout's own wrapper sets the effort.
    ("start-claude-driver.sh", ("--epic", "infra.devops"), "devops", "low"),
    ("start-claude-driver.sh", ("--epic", "practice"), "practice", "low"),
))
def test_a_host_override_sets_the_seat_model_and_effort(tmp_path: Path, name: str, args, lane: str, effort: str) -> None:
    """Defect class (#3170 D1): a launcher keeps a model or effort of its own, so a settings edit changes nothing."""
    root, env = _seat_checkout(tmp_path)
    directory = override_directory(tmp_path, {lane: {"model": INVENTED_MODEL, "effort": "low"}})
    result = run_launcher(name, *args, root=root, dry_run=False, env={**env, "LU_CONFIG_DIR": str(directory)})
    assert f"SEAT:{INVENTED_MODEL}|{effort}\n" in result.stdout, result.stdout + result.stderr


def test_an_uncertified_seat_model_is_refused_before_scope_entry(tmp_path: Path) -> None:
    """Defect class: a model without the orchestration role drives a lane from the command line or from an override."""
    root, env = _seat_checkout(tmp_path)
    directory = override_directory(tmp_path, {})
    env["LU_CONFIG_DIR"] = str(directory)
    refusal = f"model '{UNCERTIFIED_MODEL}' is not certified for the claude driver."
    asked = run_launcher(WRAPPERS[0], "--model", UNCERTIFIED_MODEL, root=root, dry_run=False, env=env)
    assert asked.returncode == 4 and refusal in asked.stderr, asked.stdout + asked.stderr
    write_lanes(directory, {"cto": {"model": UNCERTIFIED_MODEL}})
    configured = run_launcher(WRAPPERS[0], root=root, dry_run=False, env=env)
    assert configured.returncode == 2 and refusal in configured.stderr, configured.stdout + configured.stderr
    assert "SEAT:" not in asked.stdout + configured.stdout
    assert not Path(env["FAKE_STARTS"]).exists()


def test_a_lane_without_a_model_refuses_the_launch(tmp_path: Path) -> None:
    """Defect class: a missing setting falls back to a model written in code."""
    root, env = _seat_checkout(tmp_path)
    lanes = root / "lu_machinery/config/driver_lanes.json"
    data = json.loads(lanes.read_text())
    del next(lane for lane in data["lanes"] if lane["name"] == "cto")["model"]
    lanes.write_text(json.dumps(data))
    result = run_launcher(WRAPPERS[0], root=root, dry_run=False, env=env)
    assert result.returncode == 2 and "cannot read the configured claude model" in result.stderr, result.stderr
    assert "SEAT:" not in result.stdout


@pytest.mark.parametrize("name", WRAPPERS)
@pytest.mark.parametrize("override", [{"LU_CTO_INVOCATION": ""}, {"LU_CTO_INVOCATION": "9" * 32}, {"FAKE_CTO_PANE": "0"},
                                      {"FAKE_PANE_RC": "1"}, {"FAKE_INVOCATION_RC": "1"},
                                      {"FAKE_CTO_STATE": "failed"}, {"FAKE_CTO_STATE": "activating"},
                                      {"FAKE_STALL": "pane"}, {"FAKE_STALL": "invocation"}, {"FAKE_STALL": "active"}])
def test_old_invocation_or_outside_pane_cannot_launch_cto(tmp_path, name, override):
    root, env = _runtime_checkout(tmp_path)
    result = run_launcher(name, root=root, dry_run=False, env={**env, **override})
    assert result.returncode == 6 and "cto-service-required" in result.stderr
    assert not Path(env["FAKE_STARTS"]).exists()


_REPO_ROOT = Path(__file__).resolve().parents[2]


_HANDOFF_IDENTITY = machinery_path("lib/handoff_identity.sh")


_ISSUE_STREAMS = machinery_path("config/issue_streams.yaml")


_LAUNCH_PATH_MINTS = (
    _HANDOFF_IDENTITY,
    machinery_path("lib/launcher_core.sh"),
    machinery_path("session_canary/recall_core.py"),
    machinery_path("session_canary/handoff_select.py"),
)


def _infra_harness_stream_id() -> str:
    """Anchor on the live infra-harness epic so succession cannot stale this suite."""
    epics = yaml.safe_load(_ISSUE_STREAMS.read_text(encoding="utf-8"))["streams"]["infra-harness"]["epics"]
    assert epics, "infra-harness must list at least one epic in issue_streams.yaml"
    return f"epic:{int(epics[0])}"


INFRA_STREAM_ID = _infra_harness_stream_id()


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("resolver", "expected"),
    [
        ("handoff_identity_for_epic", "claude-devops"),
        ("handoff_identity_for_gemini_epic", "gemini-devops"),
        ("handoff_identity_for_codex_epic", "codex-devops"),
        ("handoff_identity_for_cursor_epic", "cursor-devops"),
    ],
)
def test_devops_resolves_to_dedicated_provider_slot(resolver: str, expected: str) -> None:
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; "$2" devops', "bash", str(_HANDOFF_IDENTITY), resolver],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("resolver", "expected"),
    [
        ("handoff_identity_for_epic", "claude-open-model-data"),
        ("handoff_identity_for_gemini_epic", "gemini-open-model-data"),
        ("handoff_identity_for_codex_epic", "codex-open-model-data"),
        ("handoff_identity_for_cursor_epic", "cursor-open-model-data"),
        ("handoff_identity_for_grok_epic", "grok-open-model-data"),
    ],
)
def test_open_model_data_resolves_to_dedicated_provider_slot(resolver: str, expected: str) -> None:
    """Empty-roster areas keep minting {provider}-{area} so concurrent lanes do
    not share handoff files or session locks (#7597, #7600)."""
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; "$2" open-model-data', "bash", str(_HANDOFF_IDENTITY), resolver],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("infra", f"infra\t{INFRA_STREAM_ID}\n"),
        ("harness", f"infra\t{INFRA_STREAM_ID}\n"),
        ("infra.fleet-comms", f"infra\t{INFRA_STREAM_ID}\n"),
        ("devops", "devops\tepic:5703\n"),
        ("infra.devops", "devops\tepic:5703\n"),
        ("atlas", "atlas\tepic:4387\n"),
        ("practice", "practice\tepic:11151\n"),
        ("practice-hub", "atlas\tepic:4387\n"),
        ("atlas.practice", "atlas\tepic:4387\n"),
        ("hramatka", "hramatka\tepic:4542\n"),
        ("hramatka.lessons", "hramatka\tepic:4542\n"),
        ("folk", "folk\tepic:2836\n"),
        ("seminars-folk", "folk\tepic:2836\n"),
        ("bio", "bio\tepic:4431\n"),
        ("seminars-bio", "bio\tepic:4431\n"),
        ("corpus", "corpus\tepic:4706\n"),
        ("corpus-channels", "corpus\tepic:4706\n"),
        ("monitor", "monitor\tepic:7919\n"),
        ("infra.monitor", "monitor\tepic:7919\n"),
        ("ops-api", "monitor\tepic:7919\n"),
        ("ops.api", "monitor\tepic:7919\n"),
    ],
)
def test_legacy_selector_outputs_remain_byte_identical(selector: str, expected: str) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; launcher_selector_resolve "$2"',
            "bash",
            str(_HANDOFF_IDENTITY),
            selector,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    ("selector", "lane", "stream", "claude_slot", "gemini_slot", "grok_slot", "codex_slot"),
    [
        ("infra.fleet-comms", "infra", INFRA_STREAM_ID, "claude-infra", "gemini-infra", "grok-infra", "codex-infra"),
        ("infra.devops", "devops", "epic:5703", "claude-devops", "gemini-devops", "grok-devops", "codex-devops"),
        ("devops", "devops", "epic:5703", "claude-devops", "gemini-devops", "grok-devops", "codex-devops"),
        ("infra.monitor", "monitor", "epic:7919", "claude-monitor", "gemini-monitor", "grok-monitor", "codex-monitor"),
        ("monitor", "monitor", "epic:7919", "claude-monitor", "gemini-monitor", "grok-monitor", "codex-monitor"),
        ("atlas.practice", "atlas", "epic:4387", "claude-atlas", "gemini-atlas", "grok-atlas", "codex-atlas"),
        ("practice-hub", "atlas", "epic:4387", "claude-atlas", "gemini-atlas", "grok-atlas", "codex-atlas"),
        (
            "hramatka.lessons",
            "hramatka",
            "epic:4542",
            "claude-hramatka",
            "gemini-hramatka",
            "grok-hramatka",
            "codex-hramatka",
        ),
        ("corpus", "corpus", "epic:4706", "claude-corpus", "gemini-corpus", "grok-corpus", "codex-corpus"),
        ("corpus-channels", "corpus", "epic:4706", "claude-corpus", "gemini-corpus", "grok-corpus", "codex-corpus"),
    ],
)
def test_dot_notation_selector_resolves_stream_and_provider_handoff(
    selector: str,
    lane: str,
    stream: str,
    claude_slot: str,
    gemini_slot: str,
    grok_slot: str,
    codex_slot: str,
) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s|%s|%s|%s|%s|%s" "$(launcher_selector_lane "$2")" "$(launcher_selector_stream "$2")" "$(handoff_identity_for_epic "$2")" "$(handoff_identity_for_gemini_epic "$2")" "$(handoff_identity_for_grok_epic "$2")" "$(handoff_identity_for_codex_epic "$2")"',
            "bash",
            str(_HANDOFF_IDENTITY),
            selector,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{lane}|{stream}|{claude_slot}|{gemini_slot}|{grok_slot}|{codex_slot}"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize("arguments", [["--epic", "atlas.epic"], ["--epic=atlas.epic"]])
def test_legacy_epic_suffix_normalizes_before_selector_resolution(arguments: list[str]) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; epic="$(handoff_epic_from_argv "${@:2}")"; printf "%s|%s" "$epic" "$(launcher_selector_lane "$epic")"',
            "bash",
            str(_HANDOFF_IDENTITY),
            *arguments,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "atlas|atlas"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_unknown_selector_fails_closed() -> None:
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; launcher_selector_resolve unknown', "bash", str(_HANDOFF_IDENTITY)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable),
    )
    assert result.returncode == 1
    assert result.stdout == ""


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_new_registry_stream_resolves_without_shell_edit(tmp_path: Path) -> None:
    """A new stream key and its infra.<key> form need only a registry row."""
    fresh_key = "future-ops"
    fresh_epic = 888001
    fixture = tmp_path / "issue_streams.yaml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "streams": {
                    fresh_key: {
                        "title": "Future operations fixture",
                        "epics": [fresh_epic, 888003],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    env = launcher_environment(LEARN_UKRAINIAN_PYTHON=sys.executable)
    env["HANDOFF_ISSUE_STREAMS_YAML"] = str(fixture)

    for selector in (fresh_key, f"infra.{fresh_key}"):
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; launcher_selector_resolve "$2"',
                "bash",
                str(_HANDOFF_IDENTITY),
                selector,
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{fresh_key}\tepic:{fresh_epic}\n"

    help_result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; launcher_selector_help',
            "bash",
            str(_HANDOFF_IDENTITY),
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert help_result.returncode == 0, help_result.stderr
    # The selector table still resolves it, but the launcher refuses a key with no
    # roster slot (#8303), so help must not advertise it.
    assert f"{fresh_key} | infra.{fresh_key}" not in help_result.stdout


@pytest.mark.usefixtures('configured_roots')
def test_launch_path_does_not_literal_mint_infra_epic() -> None:
    """Reintroducing a literal epic:4707 mint on the launch path must fail."""
    for path in _LAUNCH_PATH_MINTS:
        text = path.read_text(encoding="utf-8")
        assert "epic:4707" not in text, f"{path} reminted epic:4707"
        assert "4707" not in text, f"{path} still hard-codes 4707"


@pytest.mark.usefixtures('configured_roots')
def test_fresh_infra_stream_capsule_is_registered(tmp_path: Path, monkeypatch) -> None:
    """A successor infra epic is registered and its capsule carries no handoff-file mirror."""
    from lu_machinery.session_streams.db import SessionStreamDatabase
    from lu_machinery.session_streams.model import LeaseHolder
    from lu_machinery.session_streams.receipts import register_manifest_inventory
    from lu_machinery.session_streams.store import SessionStreamStore
    from lu_machinery.session_supervisor import LaunchRole, SessionSupervisor

    fresh_epic = 888001
    stream_id = f"epic:{fresh_epic}"
    repo = tmp_path / "repo"
    cfg = repo / "scripts" / "config"
    cfg.mkdir(parents=True)
    (cfg / "issue_streams.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "streams": {
                    "infra-harness": {
                        "title": "Infra fixture",
                        "epics": [fresh_epic],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    from lu_machinery.session_streams import inventory
    monkeypatch.setattr(inventory, "DEFAULT_STREAMS_YAML", cfg / "issue_streams.yaml")
    registration = register_manifest_inventory(store, repo, streams_yaml=cfg / "issue_streams.yaml")
    assert stream_id in registration.registered_stream_ids
    assert registration.modes[stream_id] == "inventory"

    supervisor = SessionSupervisor(store, repo_root=repo)
    lease = supervisor.open_driver(
        role=LaunchRole.DRIVER,
        stream_id=stream_id,
        holder=LeaseHolder(
            agent="probe",
            harness="probe",
            instance_id="fresh-infra-capsule",
            process_id=os.getpid(),
        ),
        lineage_id="lineage-fresh-infra",
        ttl_seconds=60,
    )
    capsule = supervisor.build_capsule(role=LaunchRole.DRIVER, stream_id=stream_id, lease=lease).as_dict()
    assert capsule["identity"]["stream_id"] == stream_id
    assert "dual_write" not in capsule
    supervisor.close_driver(role=LaunchRole.DRIVER, lease=lease)

pytestmark = [pytest.mark.usefixtures('configured_roots'), pytest.mark.usefixtures('hermetic_monitor'), pytest.mark.usefixtures('isolated_monitor_state')]


# --------------------------------------------------------------------------- DETACH step 4b: CTO workspace

_WORKSPACE_TEMPLATE = machinery_path("lib/lu-start-cto.workspace.sh").read_text()


def _render_workspace_template(path: Path, **values: str) -> Path:
    """Render the released template the way a host does: each @NAME@ becomes one quoted literal."""
    source = _WORKSPACE_TEMPLATE
    for key, value in {
        "CODEX_LAUNCHER": str(machinery_path("start-codex-cto.sh")),
        "CODEX_ENABLED": "0",
        "CODEX_ACCOUNT": "sub",
        **values,
    }.items():
        source = source.replace("@" + key + "@", shlex.quote(value))
    assert re.search(r"@[A-Z_]+@", source) is None, "every placeholder is rendered"
    path.write_text(source)
    path.chmod(0o755)
    return path


def _workspace_roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A non-Git workspace, a non-Git state root and a real primary checkout, all outside each other."""
    workspace, state, primary = tmp_path / "cto-workspace", tmp_path / "state", tmp_path / "primary"
    workspace.mkdir()
    state.mkdir(mode=0o700)
    subprocess.run(["git", "init", "-q", "-b", "main", str(primary)], check=True, timeout=30,
                   env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"})
    return workspace, state, primary


def _workspace_binding(tmp_path: Path, state: Path, primary: Path, env: dict[str, str]) -> HostLayout:
    fixture_git(primary, "remote", "add", "origin", "https://github.com/agentic-machinery/machinery.git")
    layout = build_host_layout(tmp_path / "host-binding")
    layout.data["state_root"] = str(state)
    layout.data["repos"]["machinery"] = str(primary)
    layout.data["monitor_url"] = env["LU_MONITOR_LOOPBACK"]
    layout.write()
    for key in ("FLEET_COMMS_ROOT", "LU_TASKS_DIR", "LU_GITHUB_CACHE_DIR"):
        env.pop(key, None)
    env.update(layout.env, LU_PYTHON=str(layout.python))
    return layout


def test_cto_workspace_launch_supervisor_and_driver_state_from_a_non_git_directory(tmp_path: Path) -> None:
    """Defect class: workspace mode widening the session root, interpreter or trust anchor, or
    silently falling back to a product root. From a non-Git workspace with LU_STATE_ROOT outside
    every checkout and LU_PRODUCT_ROOT unset, the package wrapper's dry run, the supervisor claim
    and the driver-state hook all run; every ambiguous root refuses before a side effect."""
    from tests.lib.test_session_supervisor_shell import _build_fake_project

    workspace, state, primary = _workspace_roots(tmp_path)
    wrapper = machinery_path("start-claude-cto.sh")
    argv_file = tmp_path / "argv"
    base = launcher_environment(tmp_path=tmp_path)
    for name in ("LU_PRODUCT_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LEARN_UKRAINIAN_STATE_ROOT", "LU_PYTHON"):
        base.pop(name, None)
    layout = _workspace_binding(tmp_path, state, primary, base)
    env = {**base, "LC_WORKSPACE_ROOT": str(workspace), "LU_PRIMARY_REPO_ROOT": str(primary),
           "LU_STATE_ROOT": str(state), "LAUNCHER_DRY_RUN": "1",
           "LAUNCHER_DRY_RUN_ARGV_FILE": str(argv_file), "LU_CLAUDE_CAP_OVERRIDE": "1"}

    def launch(entry: Path = wrapper, cwd: Path = workspace, args: tuple[str, ...] = ("--epic", "epics", "kick"),
               **changes: str | None):
        run_env = {**env, **{k: v for k, v in changes.items() if v is not None}}
        for name in (k for k, v in changes.items() if v is None):
            run_env.pop(name, None)
        return subprocess.run([str(entry), *args], cwd=cwd, env=run_env,
                              capture_output=True, text=True, check=False, timeout=60)

    result = launch()
    assert result.returncode == 0, result.stdout + result.stderr
    argv = argv_file.read_bytes().split(b"\0")[:-1]
    assert argv[0] == b"claude" and argv[argv.index(b"--agent") + 1] == b"cto"
    assert f"would verify agent extensions (workspace {workspace})" in result.stdout
    assert f"workspace {workspace}" in result.stdout
    assert "would bind cto after lease" in result.stdout
    assert not list(workspace.iterdir()) and not list(state.iterdir())

    nested = primary / "workspace"
    nested.mkdir()
    unsafe_name = tmp_path / "workspace\u200b"
    unsafe_name.mkdir()
    primary_alias = tmp_path / "primary-alias"
    primary_alias.symlink_to(primary, target_is_directory=True)
    package_alias = tmp_path / "package-alias"
    package_alias.symlink_to(wrapper.parent, target_is_directory=True)
    stray, second = tmp_path / "stray-state", tmp_path / "second-checkout"
    (stray / ".git").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(second)], check=True, timeout=30,
                   env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"})
    second_nested = second / "nested-state"
    second_nested.mkdir()
    primary_nested = primary / "nested-state"
    primary_nested.mkdir()
    second_nested_link = tmp_path / "second-nested-link"
    second_nested_link.symlink_to(second_nested, target_is_directory=True)
    for state_root in (workspace, tmp_path / "absent-state", stray, second, second_nested, primary_nested, second_nested_link):
        refused = launch(LU_STATE_ROOT=str(state_root))
        assert refused.returncode == 3 and "[legacy_conflict] LU_STATE_ROOT" in refused.stderr, (state_root, refused.stderr)
    refused = launch(args=("--epic", "infra"))
    assert refused.returncode == 2 and "fixes the lane 'epics'" in refused.stderr, refused.stderr
    for changes, cwd, message in (
        ({"LU_PYTHON": None}, workspace, "[missing_interpreter_binding]"),
        ({}, state, "LC_WORKSPACE_ROOT_CWD"),
        ({"LC_WORKSPACE_ROOT": str(nested)}, nested, "outside every Git checkout"),
        ({"LC_WORKSPACE_ROOT": str(unsafe_name)}, unsafe_name, "[invalid_invocation_git]"),
        ({"LEARN_UKRAINIAN_STATE_ROOT": str(workspace)}, workspace, "[legacy_conflict] LEARN_UKRAINIAN_STATE_ROOT"),
        ({"LU_PRODUCT_ROOT": str(workspace)}, workspace, "[legacy_conflict] LU_PRODUCT_ROOT"),
        ({"LU_PRIMARY_REPO_ROOT": str(primary_alias)}, workspace, "[legacy_conflict] LU_PRIMARY_REPO_ROOT"),
        ({"LC_WORKSPACE_ROOT": None}, workspace, "LC_WORKSPACE_ROOT_REQUIRED"),
    ):
        refused = launch(cwd=cwd, **changes)
        assert refused.returncode == 3 and message in refused.stderr, (changes, refused.stderr)
        assert "would exec" not in refused.stdout
    refused = launch(entry=machinery_path("start-kube-dojo-driver.sh"), args=())
    assert refused.returncode == 3 and "LC_WORKSPACE_ROOT_UNSUPPORTED" in refused.stderr, refused.stderr
    refused = launch(entry=package_alias / wrapper.name)
    assert refused.returncode == 3 and "absolute physical path" in refused.stderr, refused.stderr

    # Supervisor start: the capsule lands under the state root, the lease receipt in the workspace.
    project, _capture = _build_fake_project(tmp_path, state=state)
    claim = subprocess.run(
        ["bash", "-c", 'set -euo pipefail; source "$1/lu_machinery/lib/session_supervisor.sh"; '
         'claim_session_supervisor_env epic:10453 claude claude-code cto-task claude-1 "$2" start-claude-cto.sh epics; '
         'printf "%s\\n" "$SESSION_SUPERVISOR_CAPSULE_PATH"', "claim", str(project), str(workspace)],
        cwd=workspace, capture_output=True, text=True, check=False, timeout=30,
        env={**base, "LU_PRIMARY_REPO_ROOT": str(project), "LU_STATE_ROOT": str(state),
             "LU_PYTHON": str(project / ".venv/bin/python")},
    )
    assert claim.returncode == 0, claim.stdout + claim.stderr
    assert Path(claim.stdout.splitlines()[-1]).is_relative_to(state / ".agent/session-capsules")
    assert (workspace / ".claude/epics-epic/session-lease.env").is_file()
    assert not (workspace / ".agent").exists() and not (project / ".agent").exists()

    # Driver state: the pinned pointer in the workspace is injected for this project directory.
    hook_env = {**base, "CLAUDE_PROJECT_DIR": str(workspace), "LU_STATE_ROOT": str(state),
                "SESSION_EPIC": "epics",
                "SESSION_HANDOFF_AGENT": "claude-epics",
                "LU_DRIVER_STATE_FILE": str(workspace / ".claude/epics-epic/DRIVER-STATE.md")}
    for command, stdin in ((["init", "--epic", "epics"], ""), (["claude-hook"], json.dumps(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(workspace)}))):
        ran = subprocess.run([str(layout.python), "-I", "-m", "lu_machinery.driver_state", *command], cwd=workspace,
                             input=stdin, env=hook_env, capture_output=True, text=True, check=False, timeout=60)
        assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "PINNED DRIVER STATE" in json.loads(ran.stdout)["hookSpecificOutput"]["additionalContext"]


@pytest.fixture
def cto_monitor(tmp_path: Path, isolated_monitor_state):
    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "streams.sqlite3"))
    with epics_monitor_stub(store) as url:
        yield url


def _installed_cto_launch(tmp_path: Path, monitor_url: str):
    """An installed-layout package CTO wrapper, a fake Claude, a Claude account directory and an
    undeployed CTO workspace whose deployment source requires the released Claude hooks."""
    workspace, state, primary = _workspace_roots(tmp_path)
    installed = tmp_path / "installed"
    copy_launcher_sources(installed)
    scope = scope_sandbox(installed, tmp_path)
    wrapper = installed / "lu_machinery/start-claude-cto.sh"
    fake_claude = tmp_path / "scope-bin/claude"
    fake_claude.write_text("#!/bin/sh\nprintf 'CLAUDE_STARTED\\n'\n")
    fake_claude.chmod(0o755)
    account = tmp_path / "account"
    account.mkdir(mode=0o700)
    env = launcher_environment(scope, tmp_path=tmp_path, LC_WORKSPACE_ROOT=str(workspace),
                               LU_PRIMARY_REPO_ROOT=str(primary), LU_STATE_ROOT=str(state),
                               LU_MONITOR_LOOPBACK=monitor_url, DELEGATE_MONITOR_API=monitor_url,
                               LU_CLAUDE_CAP_OVERRIDE="1",
                               CLAUDE_CONFIG_DIR=str(account))
    layout = _workspace_binding(tmp_path, state, primary, env)
    inventory = json.loads(machinery_path("agent_deploy/release.v1.json").read_text())
    hooks: dict = {}
    for requirement in inventory["required_hooks"]["claude"][".claude/settings.json"]:
        hooks.setdefault(requirement["path"][-1], []).append({**requirement["group"], "hooks": requirement["hooks"]})
    source = workspace / "agents_extensions"
    (source / "claude").mkdir(parents=True)
    (source / "claude/settings.json").write_text(json.dumps({"hooks": hooks}))
    (source / "deployment.v1.json").write_text(json.dumps({
        "providers": ["claude"], "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
        "preserve": [],
    }))

    def launch(*args):
        return subprocess.run([str(wrapper), "kick", *args], cwd=workspace, env=env,
                              capture_output=True, text=True, check=False, timeout=60)

    def deploy() -> None:
        subprocess.run([str(layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--workspace",
                        "--project-root", str(workspace)], cwd=workspace, env=env, check=True,
                       capture_output=True, timeout=60)

    return launch, deploy, workspace, account


def test_cto_launch_refuses_drift(tmp_path: Path, cto_monitor: str) -> None:
    """The installed-layout CLI must reach Claude on a clean explicit deploy and refuse persistent drift."""
    launch, deploy, workspace, account = _installed_cto_launch(tmp_path, cto_monitor)
    (account / ".claude.json").write_text(json.dumps(
        {"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}))
    result = launch()
    assert result.returncode == 1 and "missing workspace digest record" in result.stderr, result.stderr
    assert not (workspace / ".claude").exists()
    deploy()
    result = launch()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CLAUDE_STARTED" in result.stdout
    for flag in ("--settings", "--setting-sources", "--plugin-dir", "--plugin-url", "--mcp-config", "--add-dir"):
        result = launch("--", flag + "=alternate")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "CLAUDE_STARTED" not in result.stdout

    deployed = workspace / ".claude/settings.json"
    deployed.chmod(0o644)
    result = launch()
    assert result.returncode == 1 and "output drift: .claude/settings.json" in result.stderr, result.stderr
    assert "CLAUDE_STARTED" not in result.stdout
    assert deployed.stat().st_mode & 0o777 == 0o644


def test_cto_launch_never_starts_claude_into_its_folder_trust_prompt(tmp_path: Path, cto_monitor: str) -> None:
    """Defect class: a seat start that blocks on an interactive prompt. Claude Code asks whether
    to trust a folder its config directory has no projects[<folder>].hasTrustDialogAccepted for,
    and an unattended CTO start never answers. The launcher starts Claude only once the workspace
    is trusted in the selected config: it keeps an existing record, writes the record the dialog
    would (every other field kept, never printed), or refuses with a typed reason first."""
    launch, deploy, workspace, account = _installed_cto_launch(tmp_path, cto_monitor)
    deploy()
    config = account / ".claude.json"
    other = {"hasCompletedOnboarding": True, "oauthAccount": {"emailAddress": "synthetic@example.invalid"},
             "projects": {"/elsewhere": {"allowedTools": ["Read"], "hasTrustDialogAccepted": False}}}
    config.write_text(json.dumps(other))
    config.chmod(0o640)

    # Untrusted: the start records the trust Claude Code's dialog would, then starts Claude.
    result = launch()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "claude workspace trust: pre-trusted" in result.stdout and "CLAUDE_STARTED" in result.stdout
    written = json.loads(config.read_text())
    assert written["projects"].pop(str(workspace)) == {
        "allowedTools": [], "mcpContextUris": [], "mcpServers": {}, "enabledMcpjsonServers": [],
        "disabledMcpjsonServers": [], "hasTrustDialogAccepted": True,
        "hasClaudeMdExternalIncludesApproved": False, "hasClaudeMdExternalIncludesWarningShown": False,
    }
    assert written == other and config.stat().st_mode & 0o777 == 0o640
    assert sorted(path.name for path in account.iterdir()) == [".claude.json"]
    assert "synthetic@example.invalid" not in result.stdout + result.stderr

    # Trusted: the record is kept as it is and Claude starts.
    before = config.stat()
    result = launch()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "claude workspace trust: trusted" in result.stdout and "CLAUDE_STARTED" in result.stdout
    assert (config.stat().st_ino, config.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    # Untrusted in a config directory it cannot write: refused with a typed reason, Claude never starts.
    config.write_text(json.dumps(other))
    account.chmod(0o500)
    try:
        result = launch()
    finally:
        account.chmod(0o700)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "CLAUDE_TRUST_REFUSED [config-unwritable]" in result.stderr
    assert "CLAUDE_STARTED" not in result.stdout
    assert json.loads(config.read_text()) == other


def test_cto_pointer_names_cto_lane_and_operator_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: the CTO pointer sends escalations to the CTO itself and renders the wrong lane."""
    from lu_machinery import driver_state

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_SEAT", raising=False)
    monkeypatch.delenv("SESSION_EPIC", raising=False)
    monkeypatch.delenv(driver_state.STATE_ENV, raising=False)
    monkeypatch.delenv(driver_state.MIN_WORKERS_ENV, raising=False)

    # 1. Template generation: CTO keeps .claude/epics-epic/DRIVER-STATE.md and the epics lease,
    #    renders one managed block with --lane cto, operator escalation, and no fixed worker-target wording.
    assert driver_state.main(["init", "--epic", "epics"]) == 0
    cto_path = tmp_path / ".claude" / "epics-epic" / "DRIVER-STATE.md"
    assert cto_path.is_file()
    cto_template = cto_path.read_text(encoding="utf-8")
    assert cto_template.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert cto_template.endswith(driver_state.MANAGED_END + "\n")
    assert "- Stream: epics" in cto_template
    assert "- Seat: cto (the launcher owns the epics lease)" in cto_template
    assert "lu-driver-state render --lane cto" in cto_template
    assert "lu-driver-state check --lane cto" in cto_template
    assert "--lane epics" not in cto_template
    assert "Ask the operator only about deleting data" in cto_template
    assert "Ask the CTO" not in cto_template
    assert "Post it through Fleet Comms" not in cto_template
    assert "End each turn with free worker slots filled with ordered work and a wait armed" in cto_template
    assert "privately configured worker target" not in cto_template
    assert "LU_DRIVER_MIN_WORKERS" not in cto_template

    # Lane driver template keeps its own lane and CTO escalation even if SESSION_SEAT=cto leaks.
    monkeypatch.setenv("SESSION_SEAT", "cto")
    assert driver_state.main(["init", "--epic", "infra"]) == 0
    infra_path = tmp_path / ".claude" / "infra-epic" / "DRIVER-STATE.md"
    assert infra_path.is_file()
    infra_template = infra_path.read_text(encoding="utf-8")
    assert infra_template.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert infra_template.endswith(driver_state.MANAGED_END + "\n")
    assert "- Stream: infra" in infra_template
    assert "- Seat: driver (one per stream; the launcher owns the lease)" in infra_template
    assert "lu-driver-state render --lane infra" in infra_template
    assert "lu-driver-state check --lane infra" in infra_template
    assert "Ask the CTO only about deleting data" in infra_template
    assert "Post it through Fleet Comms" in infra_template
    assert "Ask the operator" not in infra_template
    assert "End each turn with free worker slots filled with ready work and a wake-up armed" in infra_template
    assert "privately configured worker target" not in infra_template

    # 2. Managed-block replacement: content inside the fixed marker lines is replaced wholesale from
    #    the resolved seat identity; text outside the markers is preserved verbatim (including CRLF
    #    and outer blank lines) and never parsed or rewritten; managed instructions stay top-level
    #    even when an unclosed backtick or tilde fence precedes the markers.
    from markdown_it import MarkdownIt

    monkeypatch.delenv("SESSION_SEAT", raising=False)
    top_note = "\r\n  Top custom note (untouched)\r\n\r\n"
    bottom_note = (
        "\r\n## Pinned notes\r\n"
        "- Keep provider fact (inline `" + driver_state.MANAGED_BEGIN + "` mention stays prose)\r\n"
        "## Standing decision **policy**\r\n"
        "- User note outside markers stays untouched\r\n"
        "```text\r\n"
        "unclosed fence outside markers\r\n\r\n"
    )
    # Cross-seat copied managed block (CTO template injected on infra, and infra template injected on CTO).
    infra_from_cto = driver_state.render_injection(top_note + cto_template + bottom_note, infra_path)
    infra_from_cto_body = infra_from_cto.split("\n\n", 1)[1]
    assert infra_from_cto.count(driver_state.MANAGED_BEGIN) == 2  # 1 marker line + 1 inline prose mention
    assert infra_from_cto.count(driver_state.MANAGED_END) == 1
    assert "- Stream: infra" in infra_from_cto
    assert "- Seat: driver (one per stream; the launcher owns the lease)" in infra_from_cto
    assert "lu-driver-state render --lane infra" in infra_from_cto
    assert "lu-driver-state check --lane infra" in infra_from_cto
    assert "--lane cto" not in infra_from_cto
    assert "Ask the CTO only about deleting data" in infra_from_cto
    assert "Ask the operator" not in infra_from_cto
    assert infra_from_cto_body.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert infra_from_cto_body.endswith(driver_state.MANAGED_END + "\n\n" + top_note + bottom_note)
    assert driver_state.render_injection(infra_from_cto_body, infra_path) == infra_from_cto

    # Both injection hooks preserve internal and outer CRLFs verbatim when reading from disk.
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv(driver_state.STATE_ENV, str(infra_path))
    with infra_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(top_note + cto_template + bottom_note)
    claude_crlf = driver_state.cmd_claude_hook(
        json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "crlf", "cwd": str(tmp_path)})
    )
    assert claude_crlf["hookSpecificOutput"]["additionalContext"] == infra_from_cto
    agy_crlf = driver_state.cmd_agy_hook(json.dumps({"conversationId": "crlf", "workspacePaths": [str(tmp_path)]}))
    assert agy_crlf["injectSteps"][0]["ephemeralMessage"] == infra_from_cto
    infra_path.write_text(infra_template, encoding="utf-8")

    # Unclosed backtick or tilde fence before the markers cannot swallow the managed block.
    for fence_prefix in ("```python\nunclosed backtick fence\n", "~~~text\nunclosed tilde fence\n"):
        fenced_out = driver_state.render_injection(fence_prefix + infra_template + bottom_note, cto_path)
        fenced_body = fenced_out.split("\n\n", 1)[1]
        assert fenced_body.startswith(driver_state.MANAGED_BEGIN + "\n")
        assert fenced_body.endswith(driver_state.MANAGED_END + "\n\n" + fence_prefix + bottom_note)
        tokens = MarkdownIt().parse(fenced_body)
        headings = [
            tokens[idx + 1].content
            for idx, tok in enumerate(tokens)
            if tok.type == "heading_open" and tok.level == 0 and tok.tag == "h2"
        ]
        assert driver_state.POLICY_TITLE in headings
        assert not any(
            tok.type == "fence" and "Ask the operator only about deleting data" in tok.content for tok in tokens
        )

    cto_from_infra = driver_state.render_injection(infra_template + bottom_note, cto_path)
    cto_from_infra_body = cto_from_infra.split("\n\n", 1)[1]
    assert "- Stream: epics" in cto_from_infra
    assert "- Seat: cto (the launcher owns the epics lease)" in cto_from_infra
    assert "lu-driver-state render --lane cto" in cto_from_infra
    assert "lu-driver-state check --lane cto" in cto_from_infra
    assert "--lane infra" not in cto_from_infra
    assert "Ask the operator only about deleting data" in cto_from_infra
    assert "Ask the CTO" not in cto_from_infra
    assert cto_from_infra_body.endswith(driver_state.MANAGED_END + "\n" + bottom_note)
    assert driver_state.render_injection(cto_from_infra_body, cto_path) == cto_from_infra

    # 3. Fallback injection on pointers without markers: adds the managed block once at the top,
    #    grants the managed block explicit authority in the envelope over retained legacy text,
    #    and preserves the unmarked text verbatim (including blank lines and whitespace-only files).
    legacy_epics_template = (
        "# Driver state: epics\n\n## Epic\n- Stream: epics\n"
        "- Seat: driver (one per stream; the launcher owns the lease)\n\n"
        "## Database authority\n"
        "- First run `lu-driver-state render --lane epics`, then `lu-driver-state check --lane epics` on startup.\n\n"
        "## Standing decision policy\n"
        "- Ask the CTO only about deleting data. Post it through Fleet Comms and start the final message with `CTO-ESCALATION:`.\n"
        "- End every turn with the privately configured worker target met and a wake-up armed.\n"
        "<!-- unclosed html comment\n"
    )
    cto_unmarked = driver_state.render_injection(legacy_epics_template, cto_path)
    cto_preamble, cto_unmarked_body = cto_unmarked.split("\n\n", 1)
    assert "managed block below is authoritative for stream, seat, database lane, escalation" in cto_preamble
    assert "non-authoritative reference only" in cto_preamble
    assert "lu-driver-state render --lane cto" in cto_preamble
    assert cto_unmarked_body.startswith(driver_state.MANAGED_BEGIN + "\n")
    assert cto_unmarked_body.endswith(driver_state.MANAGED_END + "\n\n" + legacy_epics_template)
    assert cto_unmarked_body.index("Ask the operator only about deleting data") < cto_unmarked_body.index("<!-- unclosed html comment")
    assert driver_state.render_injection(cto_unmarked_body, cto_path) == cto_unmarked

    for exact_unmarked in ("\n\nnote\n\n", "   \r\n"):
        unmarked_out = driver_state.render_injection(exact_unmarked, infra_path)
        unmarked_body = unmarked_out.split("\n\n", 1)[1]
        assert unmarked_body.endswith(driver_state.MANAGED_END + "\n\n" + exact_unmarked)
        assert driver_state.render_injection(unmarked_body, infra_path) == unmarked_out

    # 4. Malformed marker arrangements fail closed with a typed ManagedBlockError / gate failure.
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-epics")
    monkeypatch.setenv(driver_state.STATE_ENV, str(cto_path))
    for bad_text in (
        f"{driver_state.MANAGED_BEGIN}\nunclosed\n",
        f"orphan\n{driver_state.MANAGED_END}\n",
        f"{driver_state.MANAGED_END}\n{driver_state.MANAGED_BEGIN}\n",
        f"{cto_template}\n{cto_template}",
    ):
        with pytest.raises(driver_state.ManagedBlockError, match="malformed managed driver-state markers"):
            driver_state.render_injection(bad_text, cto_path)
    cto_path.write_text(f"{driver_state.MANAGED_BEGIN}\nunclosed\n", encoding="utf-8")
    bad_hook = driver_state.cmd_claude_hook(
        json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "bad-markers", "cwd": str(tmp_path)})
    )
    assert "DRIVER-GATE-FAILED: malformed managed driver-state markers" in bad_hook["hookSpecificOutput"]["additionalContext"]
    failure_file = cto_path.parent / "stop-counters" / "stop-claude-bad-markers.failure.json"
    failure_record = json.loads(failure_file.read_text(encoding="utf-8"))
    assert isinstance(failure_record, dict)
    assert failure_record["code"] == "invalid_managed_block"
    cto_path.write_text(cto_template, encoding="utf-8")

    # 5. Invalid -epic directory selectors fail closed before consulting env; genuinely custom paths
    #    validate SESSION_EPIC before SESSION_SEAT=cto and fail closed on invalid selectors.
    invalid_epic_path = tmp_path / ".claude" / "Infra-epic" / "DRIVER-STATE.md"
    invalid_epic_path.parent.mkdir(parents=True, exist_ok=True)
    invalid_epic_path.write_text("# Invalid epic dir\n", encoding="utf-8")
    monkeypatch.setenv("SESSION_SEAT", "cto")
    for env_epic in (None, "infra", "epics"):
        if env_epic is None:
            monkeypatch.delenv("SESSION_EPIC", raising=False)
        else:
            monkeypatch.setenv("SESSION_EPIC", env_epic)
        invalid_dir_out = driver_state.render_injection("# Invalid epic dir\n", invalid_epic_path)
        assert "lu-driver-state render --lane <lane>" in invalid_dir_out
        assert "Ask the CTO only about deleting data" in invalid_dir_out
        assert "Ask the operator" not in invalid_dir_out
        monkeypatch.setenv(driver_state.STATE_ENV, str(invalid_epic_path))
        invalid_dir_stop = driver_state.cmd_claude_stop_hook(
            json.dumps(
                {
                    "session_id": f"invalid-dir-{env_epic or 'unset'}",
                    "cwd": str(tmp_path),
                    "hook_event_name": "Stop",
                    "last_assistant_message": "Should I proceed?",
                }
            )
        )
        assert invalid_dir_stop["decision"] == "block"
        assert "Ask the CTO only about deletes, money, security or rule changes, via Fleet Comms" in invalid_dir_stop["reason"]
        assert "Ask the operator" not in invalid_dir_stop["reason"]
        invalid_dir_pretool = driver_state.cmd_agy_pretool_hook(
            json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
        )
        assert invalid_dir_pretool["decision"] == "deny"
        assert "post to the CTO via Fleet Comms" in invalid_dir_pretool["reason"]
        assert "ask the operator" not in invalid_dir_pretool["reason"]

    custom_path = tmp_path / ".claude" / "custom" / "DRIVER-STATE.md"
    custom_path.parent.mkdir(parents=True, exist_ok=True)
    custom_path.write_text("# Custom\n", encoding="utf-8")
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "infra")
    custom_infra_with_leak = driver_state.render_injection("# Custom\n", custom_path)
    assert "lu-driver-state render --lane infra" in custom_infra_with_leak
    assert "Ask the CTO only about deleting data" in custom_infra_with_leak
    assert "Ask the operator" not in custom_infra_with_leak
    monkeypatch.setenv("SESSION_EPIC", "../invalid")
    custom_invalid_with_leak = driver_state.render_injection("# Custom\n", custom_path)
    assert "lu-driver-state render --lane <lane>" in custom_invalid_with_leak
    assert "Ask the CTO only about deleting data" in custom_invalid_with_leak
    assert "Ask the operator" not in custom_invalid_with_leak
    monkeypatch.delenv("SESSION_EPIC", raising=False)
    custom_cto = driver_state.render_injection("# Custom\n", custom_path)
    assert "lu-driver-state render --lane cto" in custom_cto
    assert "Ask the operator only about deleting data" in custom_cto
    monkeypatch.delenv("SESSION_SEAT", raising=False)

    # 6. Bare relative vs absolute paths match inside canonical epic dirs and on symlink aliases/loops.
    monkeypatch.chdir(cto_path.parent)
    bare_cto = driver_state.render_injection("# Driver state: epics\n", Path("DRIVER-STATE.md"))
    abs_cto = driver_state.render_injection("# Driver state: epics\n", cto_path)
    assert bare_cto == abs_cto
    assert "lu-driver-state render --lane cto" in bare_cto
    assert "Ask the operator only about deleting data" in bare_cto
    monkeypatch.chdir(tmp_path)

    alias = tmp_path / "DRIVER-STATE.md"
    alias.symlink_to(cto_path)
    monkeypatch.setenv("SESSION_EPIC", "infra")
    rel_out = driver_state.render_injection("# Alias\n", Path("DRIVER-STATE.md"))
    abs_out = driver_state.render_injection("# Alias\n", alias)
    assert rel_out == abs_out
    assert "lu-driver-state render --lane infra" in rel_out
    assert "Ask the CTO only about deleting data" in rel_out
    loop_dir = tmp_path / ".claude" / "epics-epic" / "loop"
    loop_dir.mkdir()
    loop_link = loop_dir / "DRIVER-STATE.md"
    loop_link.symlink_to(loop_link)
    monkeypatch.chdir(loop_dir)
    assert driver_state._epic_from_path(Path("DRIVER-STATE.md")) is None
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SESSION_EPIC", raising=False)

    # 7. Stop-hook continuation and AGY pretool deny messages follow the seat's escalation target,
    #    including custom-path pointers when SESSION_SEAT=cto leaks alongside SESSION_EPIC=infra.
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-epics")
    monkeypatch.setenv(driver_state.STATE_ENV, str(cto_path))
    cto_stop = driver_state.cmd_claude_stop_hook(
        json.dumps(
            {
                "session_id": "cto-s1",
                "cwd": str(tmp_path),
                "hook_event_name": "Stop",
                "last_assistant_message": "Should I proceed?",
            }
        )
    )
    assert cto_stop["decision"] == "block"
    assert "Ask the operator only about deletes, money, security or rule changes" in cto_stop["reason"]
    assert "Ask the CTO" not in cto_stop["reason"]
    cto_pretool = driver_state.cmd_agy_pretool_hook(
        json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
    )
    assert cto_pretool["decision"] == "deny"
    assert "ask the operator" in cto_pretool["reason"]
    assert "post to the CTO" not in cto_pretool["reason"]

    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv("SESSION_SEAT", "cto")
    monkeypatch.setenv("SESSION_EPIC", "infra")
    for pointer in (infra_path, custom_path):
        monkeypatch.setenv(driver_state.STATE_ENV, str(pointer))
        infra_stop = driver_state.cmd_claude_stop_hook(
            json.dumps(
                {
                    "session_id": f"infra-{pointer.parent.name}",
                    "cwd": str(tmp_path),
                    "hook_event_name": "Stop",
                    "last_assistant_message": "Should I proceed?",
                }
            )
        )
        assert infra_stop["decision"] == "block"
        assert "Ask the CTO only about deletes, money, security or rule changes, via Fleet Comms" in infra_stop["reason"]
        assert "Ask the operator" not in infra_stop["reason"]
        infra_pretool = driver_state.cmd_agy_pretool_hook(
            json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
        )
        assert infra_pretool["decision"] == "deny"
        assert "post to the CTO via Fleet Comms" in infra_pretool["reason"]
        assert "ask the operator" not in infra_pretool["reason"]


_DECIDE_ALONE = ("execute them", "execute it now", "never end a turn on a plan")
_WAIT_FOR_A_YES = ("question is not an order", "not ordered", "ordered work")


@pytest.mark.parametrize(
    ("epic", "says", "never_says"),
    [("epics", _WAIT_FOR_A_YES, _DECIDE_ALONE), ("infra", _DECIDE_ALONE, _WAIT_FOR_A_YES)],
)
def test_each_seat_gets_only_its_own_decision_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, epic: str, says: tuple[str, ...], never_says: tuple[str, ...]
) -> None:
    """Defect class: the CTO seat is told to start work nobody ordered, or a lane driver to wait for a yes (#4268)."""
    from lu_machinery import driver_state

    pointer = tmp_path / ".claude" / f"{epic}-epic" / "DRIVER-STATE.md"
    pointer.parent.mkdir(parents=True)
    # An older stored pointer still holds the other seat's text: each message must replace it.
    pointer.write_text(driver_state.render_template("infra" if epic == "epics" else "epics"), encoding="utf-8")
    for name, value in {
        driver_state.STATE_ENV: str(pointer),
        "SESSION_EPIC": epic,
        "SESSION_HANDOFF_AGENT": f"claude-{epic}",
        "CLAUDE_PROJECT_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(name, value)
    for name in (driver_state.MIN_WORKERS_ENV, "SESSION_SEAT", "LEARN_UKRAINIAN_DISPATCH_TASK_ID"):
        monkeypatch.delenv(name, raising=False)

    event = {"session_id": "s1", "cwd": str(tmp_path)}
    prompt = driver_state.cmd_claude_hook(json.dumps({**event, "hook_event_name": "UserPromptSubmit"}))
    stop = driver_state.cmd_claude_stop_hook(
        json.dumps({**event, "hook_event_name": "Stop", "last_assistant_message": "Should I proceed?"})
    )
    dialog = driver_state.cmd_agy_pretool_hook(
        json.dumps({"workspacePaths": [str(tmp_path)], "toolCall": {"name": "ask_question"}})
    )
    texts = {
        "prompt": prompt["hookSpecificOutput"]["additionalContext"],
        "stop": stop["reason"],
        "dialog": dialog["reason"],
    }
    for where, text in texts.items():
        assert not [words for words in never_says if words in text], where
        assert [words for words in says if words in text], where
    assert all(words in texts["prompt"] for words in says if words != "execute it now")
    # Both seats: no override is ever asked for, and the owner's list stays.
    assert "Never ask for an admission or gate override" in texts["prompt"]
    assert "only about deleting data, spending money, security or secrets, rule changes" in texts["prompt"]


def test_cto_prompt_does_not_rearm_wakes_after_restart(tmp_path):
    """A CTO inheriting ordinary driver instructions would start worker waits after requesting a restart."""
    log = tmp_path / "launch"
    result = run_launcher("start-claude-cto.sh", "--epic", "epics", "--model", "claude-opus-5-6", "KICK",
                          env={"LAUNCHER_DRY_RUN_ARGV_FILE": str(log)})
    assert result.returncode == 0, result.stderr
    prompt = log.read_bytes().decode().removesuffix("\0").split("\0")[-1]
    assert "cto/references/handoff.md" in prompt and "one short handoff_note" in prompt
    assert "lu-start-cto --restart as your final action" in prompt and "a wake-up armed" not in prompt


def test_start_grok_cto_refuses_unopened_fast_ukrainian_and_runs_dry_run_when_opened(tmp_path: Path) -> None:
    """Defect class: start-grok-cto.sh admits unopened Grok 5, a fast variant, Ukrainian content seat, --force, or in-workspace GROK_HOME, or leaks private role text in dry-run (AC-01, AC-03)."""
    layout = build_host_layout(tmp_path / "layout")
    workspace = (tmp_path / "cto-workspace").resolve()
    workspace.mkdir()
    role_file = (tmp_path / "CTO-ROLE-PROMPT.txt").resolve()
    role_file.write_text("Private CTO role text that must stay redacted in dry-run.\n", encoding="utf-8")
    role_file.chmod(0o600)
    grok_home = (tmp_path / "grok-home").resolve()
    grok_home.mkdir()
    (grok_home / "auth.json").write_text('{"default": {"key": "stub"}}\n', encoding="utf-8")

    launcher = machinery_path("start-grok-cto.sh").resolve()
    base_env = launcher_environment(
        tmp_path=tmp_path,
        LU_HOST_CONTEXT=str(layout.file),
        LU_PYTHON=str(layout.python),
        LC_WORKSPACE_ROOT=str(workspace),
        GROK_HOME=str(grok_home),
        LAUNCHER_DRY_RUN="1",
    )
    for conflict in ("LU_TASKS_DIR", "LU_GITHUB_CACHE_DIR", "FLEET_COMMS_ROOT", "LU_MONITOR_LOOPBACK", "DELEGATE_MONITOR_API"):
        base_env.pop(conflict, None)

    # 1. --help works without side effects.
    help_run = subprocess.run([str(launcher), "--help"], cwd=workspace, env=base_env,
                              capture_output=True, text=True, timeout=15, check=False)
    assert help_run.returncode == 0
    assert "--role-file" in help_run.stdout

    # 2. --force and malformed args refuse with exit 2.
    for bad_args in (["--force"], ["--role-file", "relative/path.txt"], ["--role-file", str(role_file), "--force"]):
        bad = subprocess.run([str(launcher), *bad_args], cwd=workspace, env=base_env,
                             capture_output=True, text=True, timeout=15, check=False)
        assert bad.returncode == 2
        assert "CTO_GROK_ARGUMENTS_REFUSED" in bad.stderr

    # 3. Ukrainian content seat refuses with GROK_UKRAINIAN_REFUSED (AC-03).
    uk = subprocess.run([str(launcher), "--role-file", str(role_file)], cwd=workspace,
                        env={**base_env, "LU_RULES_SEAT": "content"},
                        capture_output=True, text=True, timeout=15, check=False)
    assert uk.returncode == 2
    assert "GROK_UKRAINIAN_REFUSED" in uk.stderr

    # 4. GROK_HOME inside workspace refuses with exit 3.
    inside_home = workspace / ".grok"
    inside_home.mkdir()
    inside = subprocess.run([str(launcher), "--role-file", str(role_file)], cwd=workspace,
                            env={**base_env, "GROK_HOME": str(inside_home)},
                            capture_output=True, text=True, timeout=15, check=False)
    assert inside.returncode == 3
    assert "GROK_HOME" in inside.stderr

    # 5. Default catalog (observed_name: null) refuses with one clear sentence (AC-01).
    unopened = subprocess.run([str(launcher), "--role-file", str(role_file)], cwd=workspace, env=base_env,
                              capture_output=True, text=True, timeout=15, check=False)
    assert unopened.returncode == 4
    err_lines = [line for line in unopened.stderr.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert err_lines[0].startswith("CTO_GROK_UNOPENED:")
    assert "models.xai-grok5.observed_name" in err_lines[0]
    assert "docs/runbooks/grok-5.md" in err_lines[0]

    # 6. Fast variant in catalog override is refused (AC-03).
    fast_cfg = tmp_path / "fast-cfg"
    fast_cfg.mkdir()
    (fast_cfg / "model_catalog.yaml").write_text(
        "models:\n  xai-grok5:\n    observed_name:\n      selector: grok-5-fast\n      reported: grok-5-fast\n",
        encoding="utf-8",
    )
    fast = subprocess.run([str(launcher), "--role-file", str(role_file)], cwd=workspace,
                          env={**base_env, "LU_CONFIG_DIR": str(fast_cfg)},
                          capture_output=True, text=True, timeout=15, check=False)
    assert fast.returncode != 0
    assert "fast" in fast.stderr.lower()

    # 7. Opened non-fast catalog override succeeds in dry-run with redacted CTO policy and --no-subagents.
    open_cfg = tmp_path / "open-cfg"
    open_cfg.mkdir()
    (open_cfg / "model_catalog.yaml").write_text(
        "models:\n  xai-grok5:\n    observed_name:\n      selector: grok-5\n      reported: grok-5-build\n",
        encoding="utf-8",
    )
    argv_file = tmp_path / "grok-argv.bin"
    opened = subprocess.run([str(launcher), "--role-file", str(role_file)], cwd=workspace,
                            env={**base_env, "LU_CONFIG_DIR": str(open_cfg),
                                 "LAUNCHER_DRY_RUN_ARGV_FILE": str(argv_file)},
                            capture_output=True, text=True, timeout=15, check=False)
    assert opened.returncode == 0, f"stdout={opened.stdout}\nstderr={opened.stderr}"
    assert "Private CTO role text" not in opened.stdout
    assert "Private CTO role text" not in argv_file.read_text(encoding="utf-8")
    argv = argv_file.read_bytes().decode("utf-8").removesuffix("\0").split("\0")
    assert argv[argv.index("-m") + 1] == "grok-5"
    assert argv[argv.index("--effort") + 1] == "high"
    assert "--no-subagents" in argv
    assert "--no-plan" in argv
    assert "--always-approve" in argv
    assert argv[argv.index("--rules") + 1] == "<CTO policy>"
    assert "cto/references/grok.md" in argv[-1]
    assert "Ukrainian" in argv[-1]
    assert f"stream={EPICS_STREAM} agent=grok harness=grok-cli" in opened.stdout
