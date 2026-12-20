"""The daily tool readiness check (#3073): evidence, history and cases."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lu_machinery.ops import tool_readiness as tr

NONCE = "ab12cd34"


def _claude(name: str, arguments: dict, output: str, *, error: bool = False) -> list[str]:
    return [
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": name + output[:8], "name": name, "input": arguments}]}}),
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": name + output[:8], "content": output, "is_error": error}]}}),
    ]


def _codex(command: str, output: str) -> list[str]:
    return [json.dumps({"type": "item.completed", "item": {
        "type": "command_execution", "command": command, "aggregated_output": output}})]


def _agy(command: str, output: str) -> list[str]:
    return [json.dumps({"event": "step_update", "step_update": {
        "step_type": "tool", "state": "DONE", "tool_name": "run_command",
        "tool_info": {"parameters": {"CommandLine": command}, "output": output}}})]


def _judge(lines: list[str], *tools: str, status: str = "done") -> dict:
    return tr.judge(tools, list(tr.tool_calls(lines)), NONCE, status)


PYTEST = ".venv/bin/python -m pytest -q x.py"


@pytest.mark.parametrize("log", [
    lambda out: _claude("Bash", {"command": PYTEST}, out), lambda out: _codex(PYTEST, out), lambda out: _agy(PYTEST, out),
], ids=["claude", "codex", "agy"])
def test_missing_pytest_is_a_failure_with_its_error_text(log) -> None:
    """Defect class: a reviewer whose interpreter has no pytest goes unnoticed (the audit's largest gap)."""
    assert _judge(log(f"3 passed in 0.1s\nTR:{NONCE}:tests:0"), "tests")["tests"]["status"] == tr.PASS
    failed = _judge(log(f"No module named pytest\nTR:{NONCE}:tests:1"), "tests")["tests"]
    assert (failed["status"], failed["reason"]) == (tr.FAIL, "tool_failed")
    assert "No module named pytest" in failed["error"]


def test_a_tool_the_finished_task_never_called_fails() -> None:
    """Defect class: Sources is not attached, the agent silently carries on, and the check reads as fine."""
    assert _judge([], "sources")["sources"] == {"status": tr.FAIL, "reason": "tool_never_called", "error": None}
    cut_short = _judge([], "sources", status="timeout")["sources"]
    assert (cut_short["status"], cut_short["reason"]) == (tr.NOT_RUN, "task_timeout")


def test_an_agents_claim_is_not_evidence() -> None:
    """Defect class: the result is inferred from what the agent reports instead of from tool output."""
    claim = f"All good: 3 passed\nTR:{NONCE}:tests:0"
    said = [json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": claim}]}})]
    assert _judge(said, "tests")["tests"]["status"] == tr.FAIL
    echoed = _claude("Bash", {"command": "echo done"}, claim)
    assert _judge(echoed, "tests")["tests"]["status"] == tr.FAIL


def test_exit_zero_with_the_wrong_content_fails() -> None:
    """Defect class: a relay answers successfully but returns nothing useful."""
    assert _judge(_codex("gh pr view 1", f"\nTR:{NONCE}:github:0"), "github")["github"]["status"] == tr.FAIL


def test_error_text_carries_no_host_path() -> None:
    """Defect class: a raw tool error puts a host path on a public panel."""
    text = tr.public_error("OSError: /srv/private/area/file.py missing")
    assert "/srv" not in text and "missing" in text


def _run(number: int, **tools: str) -> dict:
    return {"schema": tr.RUN_SCHEMA, "run_id": f"r{number}", "finished_at": f"2026-12-{number:02d}T05:00:00Z",
            "cells": [{"server": "server-2", "seat": "reviewer-codex", "role": "reviewer", "family": "openai",
                       "mode": "read-only", "tools": {
                tool: {"status": status, "reason": None, "error": None} for tool, status in tools.items()}}]}


CASE = "tool-readiness:server-2:reviewer-codex:github"


def test_case_opens_once_survives_not_run_and_clears_on_pass(tmp_path: Path) -> None:
    """Defect class: a run that measured nothing closes an open incident, or every failing day opens a new one."""
    sent: list[str] = []

    def record(number: int, status: str) -> dict:
        return tr.record_run(tmp_path, _run(number, github=status), owner="claude-cto",
                             notify=lambda _to, body, _key: sent.append(body) is None)

    assert record(1, tr.FAIL)["opened"] == [CASE]
    assert record(2, tr.FAIL) == {"opened": [], "resolved": []}
    assert record(3, tr.NOT_RUN) == {"opened": [], "resolved": []}
    assert list(tr.open_cases(tmp_path)) == [CASE]
    assert record(4, tr.PASS)["resolved"] == [CASE]
    assert tr.open_cases(tmp_path) == {}
    assert [body.splitlines()[1].split()[0] for body in sent] == ["OPEN", "CLEARED"]


def test_an_undelivered_case_message_is_sent_again(tmp_path: Path) -> None:
    """Defect class: one failed Fleet publish leaves an open incident that nobody was told about."""
    sent: list[str] = []
    tr.record_run(tmp_path, _run(1, github=tr.FAIL), owner="claude-cto", notify=lambda *_: False)
    tr.record_run(tmp_path, _run(2, github=tr.FAIL), owner="claude-cto", notify=lambda _t, body, _k: sent.append(body) is None)
    tr.record_run(tmp_path, _run(3, github=tr.FAIL), owner="claude-cto", notify=lambda _t, body, _k: sent.append(body) is None)
    assert len(sent) == 1


def test_change_skips_runs_that_measured_nothing() -> None:
    """Defect class: pass, not run, fail reads as a first result, so a regression is not reported."""
    runs = [_run(1, github=tr.PASS, tests=tr.FAIL), _run(2, github=tr.NOT_RUN, tests=tr.NOT_RUN),
            _run(3, github=tr.FAIL, tests=tr.PASS, push=tr.PASS)]
    assert {key[2]: value for key, value in tr.changes(runs).items()} == {
        "github": "broke", "tests": "recovered", "push": "first_result"}


def test_a_line_cut_short_by_a_crash_does_not_swallow_the_next_run(tmp_path: Path) -> None:
    """Defect class: a torn append merges with the next row and both runs are lost from history."""
    tr.record_run(tmp_path, _run(1, github=tr.PASS), owner="claude-cto", notify=lambda *_: True)
    with (tmp_path / tr.STATE_DIR / tr.RUNS_FILE).open("a", encoding="utf-8") as handle:
        handle.write('{"schema": "tool-rea')
    tr.record_run(tmp_path, _run(2, github=tr.PASS), owner="claude-cto", notify=lambda *_: True)
    runs, unreadable = tr.read_runs(tmp_path)
    assert [run["run_id"] for run in runs] == ["r1", "r2"] and unreadable == 1


def test_packaged_config_names_every_role_and_only_known_tools() -> None:
    """Defect class: a role drops out of the daily check, or a typo names a tool that is never measured."""
    config = tr.load_config()
    assert {"writer", "reviewer", "recon"} <= {seat.role for seat in config.seats}
    assert "coordinator" in {seat.role for seat in (*config.seats, *config.unmeasured)}
    values = dict.fromkeys(("pr", "slug", "branch", "task_id"), "1")
    for seat in config.seats:
        text = tr.brief(seat.tools, NONCE, values)
        assert all(tr.CHECKS[tool].command_has in text for tool in seat.tools if tool != tr.SOURCES)


def test_a_seat_that_is_never_measured_opens_a_case_on_the_second_run(tmp_path: Path) -> None:
    """Defect class: every launch is refused, each cell reads "not run" for weeks and nobody is told."""
    record = [tr.record_run(tmp_path, _run(n, github=tr.NOT_RUN), owner="claude-cto", notify=lambda *_: True) for n in (1, 2, 3)]
    assert [row["opened"] for row in record] == [[], [CASE], []]


def _seat_run(tmp_path: Path, codes: list[int], log: list[str]) -> tuple[dict, list[float]]:
    config = tr.load_config()
    seat = next(seat for seat in config.seats if seat.id == "recon-claude")
    slept: list[float] = []
    (tmp_path / "log").write_text("\n".join(log), encoding="utf-8")

    def command(argv, _timeout):
        code = codes.pop(0) if "dispatch" in argv[4:5] else 0
        return subprocess.CompletedProcess(argv, code, "", "release hold active" if code else "")

    cell = tr.run_seat(config, seat, "server-1", "main", "toolcheck-1", slug="o/r", pr=7, command=command,
                       read_record=lambda _task: {"status": "done", "log_paths": {"stdout": str(tmp_path / "log")}},
                       settings=tr.RunSettings(launch_window_s=5, sleep=slept.append, clock=lambda: float(len(slept) * 3)))
    return cell["tools"], slept


def test_a_refused_launch_is_not_run_and_a_deferred_one_is_retried(tmp_path: Path) -> None:
    """Defect class: a busy host or a release hold is reported as broken tools."""
    tools, slept = _seat_run(tmp_path, [3, 3, 3, 3], [])
    assert {row["reason"] for row in tools.values()} == {"launch_deferred"} and len(slept) == 2
    assert {row["status"] for row in tools.values()} == {tr.NOT_RUN}
    tools, _ = _seat_run(tmp_path, [2], [])
    assert {(row["status"], row["reason"]) for row in tools.values()} == {(tr.NOT_RUN, "launch_refused")}
    tools, slept = _seat_run(tmp_path, [3, 0], _claude("mcp__sources__verify_word", {"word": "x"}, "книга: noun"))
    assert len(slept) == 1 and tools["sources"]["status"] == tr.PASS and tools["github"]["reason"] == "tool_never_called"


def test_weekly_table_counts_the_week_and_never_hides_a_gap(tmp_path: Path) -> None:
    """Defect class: the retro's table shows only passes, or an empty week reads as a good one."""
    for number, status in ((1, tr.FAIL), (10, tr.PASS), (11, tr.FAIL), (12, tr.NOT_RUN)):
        tr.record_run(tmp_path, _run(number, github=status), owner="claude-cto", notify=lambda *_: True)
    until = datetime(2026, 12, 13, tzinfo=UTC)
    runs, _ = tr.read_runs(tmp_path)
    rows = tr.weekly(runs, tr.open_cases(tmp_path), until=until)
    assert rows == [{"server": "server-2", "role": "reviewer", "tool": "github", "pass": 1, "fail": 1, "not_run": 1,
                     "last": "not_run", "open_cases": 1}]
    assert "| server-2 | reviewer | github | 1 | 1 | 1 | not run | 1 |" in tr.weekly_markdown(rows, 3, until)
    assert "nothing is known" in tr.weekly_markdown([], 0, until)
