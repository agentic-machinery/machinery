"""Seat models and efforts come from configuration, and a host override changes them (#3170 D1, slice S01).

Each test names the defect class it catches (docs/best-practices/test-quality.md).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError, cli, load_config
from lu_machinery.dispatcher import runtime_context
from lu_machinery.review.model_catalog import (
    ModelCatalogError,
    configured_seat,
    driver_model_refusal,
    load_model_catalog,
    session_model_refusal,
)
from tests.helpers import current_sol
from tests.helpers.lane_overrides import (
    INVENTED_MODEL,
    UNCERTIFIED_MODEL,
    override_directory,
    write_lanes,
    write_override,
)

CURRENT_SOL = current_sol()


def test_get_prints_effective_values_one_per_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: a shell reader gets the packaged value, another order, or decoration around the value."""
    directory = override_directory(tmp_path, {"cto": {"model": INVENTED_MODEL}})
    write_override(directory, "pool_pace.yaml", {"subscription_pools": {"claude:a": {"deplete_within_hours": 120}}})
    command = ["--override-dir", str(directory), "get"]
    assert cli.main([*command, "driver_lanes.json", "lanes.cto.model", "lanes.cto.effort", "claude_handoff_pct"]) == 0
    handoff = load_config("driver_lanes.json", env={}).data["claude_handoff_pct"]
    assert capsys.readouterr().out == f"{INVENTED_MODEL}\nhigh\n{handoff}\n"
    assert cli.main([*command, "pool_pace.yaml", "subscription_pools.claude:a.deplete_within_hours"]) == 0
    assert capsys.readouterr().out == "120\n"
    # A mapping key that itself holds dots stays reachable, and a boolean prints as configuration spells it.
    assert cli.main([*command, "model_catalog.yaml", "models.gpt-6.2-sol.family", "orchestrator_seats.codex.cto.effort"]) == 0
    assert capsys.readouterr().out == "openai\nhigh\n"


@pytest.mark.parametrize("key", (
    "lanes.no-such-lane.model", "lanes.cto.no_such_field", "lanes.cto.model.deeper", "no_such_key", "lanes", "lanes.cto", "",
))
def test_get_refuses_an_unknown_or_unusable_key_without_output(key: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: a mistyped key prints nothing with status 0, or prints the good keys, and a launcher uses them."""
    assert cli.main(["get", "driver_lanes.json", "lanes.cto.model", key]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "driver_lanes.json" in printed.err and repr(key) in printed.err


def test_get_refuses_a_value_that_would_shift_the_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: an empty or two-line value gives the next setting to the wrong shell variable."""
    for value in ("", "one\ntwo"):
        monkeypatch.setattr(cli, "load_config", lambda name, value=value, **_: type("R", (), {"data": {"key": value}}))
        assert cli.main(["get", "driver_lanes.json", "key"]) == 1
        printed = capsys.readouterr()
        assert printed.out == "" and "line break" in printed.err


def test_a_lane_override_may_change_model_effort_and_account_only(tmp_path: Path) -> None:
    """Defect class: the D1 opening of ``lanes`` also lets a settings edit change a command, a path or the lane list."""
    accounts = load_config("agent_defaults.yaml", env={}).data["accounts"]
    allowed = {"model": INVENTED_MODEL, "effort": "low", "account": accounts["claude"]["subscription_labels"][-1]}
    directory = override_directory(tmp_path, {"cto": allowed})
    lanes = {lane["name"]: lane for lane in load_config("driver_lanes.json", override_dir=directory).data["lanes"]}
    assert allowed.items() <= lanes["cto"].items()

    packaged = lanes["cto"]
    fields = (packaged.keys() | {"kick", "path_prepend", "new_field"}) - {"name", *allowed}
    for field in sorted(fields):
        value = not packaged[field] if isinstance(packaged.get(field), bool) else (
            ["changed"] if isinstance(packaged.get(field), list) or field == "path_prepend" else "changed")
        write_lanes(directory, {"cto": {field: value}})
        with pytest.raises(ConfigOverrideError):
            load_config("driver_lanes.json", override_dir=directory)
    for change in ({"new_field": None}, {"account": None}, {"account": "no-such-account"}, {"model": UNCERTIFIED_MODEL}, {"model": "vendor-model-3"},
                   {"model": CURRENT_SOL}, {"effort": "no-such-effort"}):
        write_lanes(directory, {"cto": change})
        with pytest.raises(ConfigOverrideError, match=r"lanes\.cto\."):
            load_config("driver_lanes.json", override_dir=directory)
    rows = load_config("driver_lanes.json", env={}).data["lanes"]
    for changed in (rows[1:], rows[::-1], [*rows, {**rows[0], "name": "extra", "session": "extra"}]):
        write_override(directory, "driver_lanes.json", {"lanes": changed})
        with pytest.raises(ConfigOverrideError):
            load_config("driver_lanes.json", override_dir=directory)


def test_every_packaged_lane_has_a_certified_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the installed lane file names a model or effort that its own launcher refuses."""
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)
    for lane in load_config("driver_lanes.json").data["lanes"]:
        assert configured_seat(lane["kind"], lane["epic"]) == (lane["model"], lane["effort"])
        assert driver_model_refusal(lane["kind"], lane["model"], lane["effort"]) is None, lane["name"]


def test_seats_without_a_lane_row_follow_their_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a lane without a row, or a provider without lanes, runs on a value that no setting changes."""
    directory = override_directory(tmp_path, {"cto": {"model": INVENTED_MODEL, "effort": "low"}, "harness": {"effort": "medium"}})
    write_override(directory, "agent_defaults.yaml", {"agents": {"codex": {"default_effort": "medium"}, "muse": {"default_effort": "low"}}})
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    assert configured_seat("claude", "no-such-lane") == configured_seat("claude") == (INVENTED_MODEL, "low")
    assert configured_seat("codex", "monitor") == configured_seat("codex") == (CURRENT_SOL, "medium")
    # An alias takes its lane's row, and a lane whose alias names another handoff slot keeps its own.
    assert configured_seat("codex", "infra.monitor") == configured_seat("codex", "ops-api") == (CURRENT_SOL, "medium")
    assert configured_seat("codex", "curriculum-upgrade") == (CURRENT_SOL, "high")
    assert configured_seat("muse")[1] == "low"
    seat = load_model_catalog()["orchestrator_seats"]["agy"]
    assert configured_seat("gemini") == (f"{seat['model_id']}-{seat['effort']}", seat["effort"])


def test_catalog_lists_decide_the_alias_the_session_and_the_short_rules_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a launcher alias, the Codex session list or the short-rules model stays written in code."""
    assert configured_seat("claude", alias="fable")[0] == "claude-fable-5-1"
    assert session_model_refusal("codex", INVENTED_MODEL) is not None
    directory = override_directory(tmp_path, {})
    catalog = json.loads((directory / "model_catalog.yaml").read_text(encoding="utf-8"))
    write_override(directory, "model_catalog.yaml", {
        "models": {
            **catalog["models"], "claude-fable-5-1": {"launcher_alias": "other"},
            INVENTED_MODEL: {**catalog["models"][INVENTED_MODEL], "launcher_alias": "fable"},
        },
        "execution_routing": {"short_rules": {"model_id": INVENTED_MODEL}},
        "orchestrator_seats": {"codex": {"session_models": [INVENTED_MODEL]}},
    })
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    assert configured_seat("claude", alias="fable")[0] == INVENTED_MODEL
    assert session_model_refusal("codex", INVENTED_MODEL) is None
    assert "approved models are vendor-model-1" in session_model_refusal("codex", CURRENT_SOL)
    assert runtime_context._short_rules_model() == INVENTED_MODEL
    with pytest.raises(ModelCatalogError, match="no single catalog model"):
        configured_seat("claude", alias="no-such-family")


@pytest.mark.parametrize("model, effort, starts", (("default", "", 2), ("opus", "", 2), ("claude-opus-5-6", "high", 1)))
def test_the_launcher_reads_a_seat_in_one_interpreter_start(tmp_path: Path, model: str, effort: str, starts: int) -> None:
    """Defect class: each value costs its own interpreter start (slice S01 allows one more than before; it was three)."""
    log = tmp_path / "starts.log"
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\necho start >> "{log}"\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    core = machinery_path("lib/launcher_core.sh")
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && LC_PROVIDER=claude LC_MODE=driver LC_GOVERNOR=0 LC_EPIC="" LC_MODEL_CLI=0 '
         'LC_MODEL="$2" LC_EFFORT="$3" && launcher_configure_seat && launcher_check_model && echo "$LC_MODEL|$LC_EFFORT"',
         "seat", str(core), model, effort],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LU_PYTHON": str(python)}, cwd=core.parents[2],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "claude-opus-5-6|high\n"
    assert log.read_text(encoding="utf-8").count("start") == starts
