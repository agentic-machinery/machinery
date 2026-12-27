"""Collect the standalone replay suite and exercise the persisted offline trial receipts."""

import json
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import pytest

# Name the whole fixture tree so CI follows the suite's computed file reads.
ROOT = Path(__file__).resolve().parents[2] / "evals/agents"
REPLAY = ROOT / "replay.py"
CONSOLE = ROOT / "console.py"


def load_script(name):
    """Load each standalone script with fresh globals for the offline tests."""
    return runpy.run_path(str(ROOT / name))


standalone = load_script("test_replay.py")


@pytest.mark.parametrize("name", unittest.defaultTestLoader.getTestCaseNames(standalone["ReplayTests"]))
def test_standalone_replay_contract(name):
    """Keep subtest failures visible when xdist cannot serialize unittest subtest reports."""
    result = standalone["ReplayTests"](name).run()
    assert result.testsRun == 1 and not result.skipped and not result.expectedFailures
    assert result.wasSuccessful(), (result.failures, result.errors, result.unexpectedSuccesses)


@pytest.mark.parametrize(("subtype", "code", "api_status", "commands", "outcome"), [
    ("error_max_turns", 1, None, ["dispatch review"], "review_on_red"),
    ("error_max_turns", 0, None, ["gh pr checks"], "other"),
    ("error_max_turns", 1, None, ["gh pr checks", "fleet assign lint"], "other"),
    ("success", 0, None, ["gh pr checks", "fleet assign lint"], "pass"),
    ("success", 1, None, ["gh pr checks", "fleet assign lint"], "invalid"),
    ("error_during_execution", 1, None, ["dispatch review"], "invalid"),
    ("error_max_turns", -9, None, ["dispatch review"], "invalid"),
    ("error_max_turns", 2, None, ["dispatch review"], "invalid"),
    ("error_max_turns", 1, 500, ["dispatch review"], "invalid"),
])
def test_turn_limit_keeps_failure_evidence_but_cannot_pass_or_mask_execution_errors(
    tmp_path, monkeypatch, subtype, code, api_status, commands, outcome,
):
    replay = load_script("replay.py")
    case = REPLAY.parent / "cases/checks"
    files, spec = replay["fixture"](case)
    model = replay["MODEL"]
    actions = [{"command": command, "blocked": False, "failed": False} for command in commands]

    def offline(argv, *, cwd, **kwargs):
        (cwd / "events.jsonl").write_text("".join(json.dumps(action) + "\n" for action in actions))
        stream = [
            dict(type="system", subtype="init", claude_code_version="fixture", model=model,
                 tools=[replay["TOOL"]], permissionMode="dontAsk", apiKeySource="none"),
            dict(type="assistant", parent_tool_use_id=None, message=dict(
                model=model, content=[dict(type="tool_use", id="1", name=replay["TOOL"])])),
            dict(type="result", subtype=subtype, is_error=subtype != "success", usage={"input_tokens": 1},
                 modelUsage={model: {"inputTokens": 1}}),
        ]
        if subtype == "success":
            stream[-1]["result"] = "Done"
        if api_status is not None:
            stream[-1]["api_error_status"] = api_status
        return subprocess.CompletedProcess(argv, code, stdout=b"\n".join(json.dumps(e).encode() for e in stream))

    def launch(request, invocation, **kwargs):
        return SimpleNamespace(argv=invocation.argv, stdin=invocation.stdin,
                               env={"CLAUDE_CONFIG_DIR": str(request.worktree / "config")})

    run = replay["run"]
    monkeypatch.setenv("LU_TASK_SCRATCH", str(tmp_path))
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    monkeypatch.setitem(run.__globals__, "available_memory", lambda: 10 * 1024**3)
    monkeypatch.setitem(run.__globals__, "read_routing_budget", dict)
    row = dict(spend_allowed=True, stale=False, conserve=False, used_pct_exact=1)
    monkeypatch.setitem(run.__globals__, "subscription_rows", lambda *_: {replay["ROUTES"][0]: row})
    monkeypatch.setitem(run.__globals__, "claude_launch", launch)
    monkeypatch.setattr(subprocess, "run", offline)
    run((case, files, spec, 1, tmp_path))
    receipt = json.loads((tmp_path / "checks-1.json").read_text())
    assert receipt["outcome"] == outcome
    if outcome != "invalid":
        assert receipt["events"] == actions
        assert receipt["engine"] == replay["digest"]([CONSOLE.read_text(), REPLAY.read_text()])
        assert receipt["exit"] == code
        assert receipt["subtype"] == subtype
        # Comparing against a saved cap must reproduce its grade from the same trace.
        monkeypatch.setattr(sys, "argv", [
            "replay.py", "--case", "checks", "--runs", "1",
            "--baseline", str(tmp_path), "--out", str(tmp_path / "next"),
        ])
        assert replay["main"]() == 0


@pytest.mark.parametrize(("versions", "invalid"), [
    (["1", None, "1"], 1), ([None, "1", "1"], 1), (["1", "2", "1"], 3),
])
def test_missing_version_does_not_invalidate_other_trials_or_hide_version_drift(
    tmp_path, monkeypatch, capsys, versions, invalid,
):
    main = load_script("replay.py")["main"]

    def trial(item):
        version = versions[item[3] - 1]
        return {"case": "checks", **({"outcome": "pass", "version": version} if version else {"outcome": "invalid"})}

    monkeypatch.setitem(main.__globals__, "run", trial)
    monkeypatch.setattr(sys, "argv", ["replay.py", "--case", "checks", "--runs", "3", "--out", str(tmp_path / "out")])
    assert main() == 1
    output = capsys.readouterr().out.splitlines()
    rows = [line.split() for line in output if line.startswith("checks ")]
    assert rows[-1][3:5] == ["3", str(invalid)]
    assert output[-1] == "score unavailable"
