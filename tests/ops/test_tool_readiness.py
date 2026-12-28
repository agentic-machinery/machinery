"""The daily tool readiness check (#3073): evidence, history and cases."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError, load_config
from lu_machinery.ops import tool_readiness as tr
from lu_machinery.orchestration.process_identity import CommandResult

NONCE = "ab12cd34"
GREEN_PR = CommandResult(0, json.dumps({"state": "OPEN", "statusCheckRollup": [
    {"__typename": "CheckRun", "workflowName": "CI", "name": "tests", "conclusion": "SUCCESS"}]}), "")


def test_runtime_override_cannot_redirect_canary_dispatch(tmp_path: Path, monkeypatch, capsys) -> None:
    """A settings edit must never redirect dispatch or print its contents in a traceback."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    (tmp_path / "tool_readiness.yaml").write_text("owner: other-owner\n", encoding="utf-8")
    monkeypatch.setattr(tr, "servers", lambda: pytest.fail("invalid settings reached server discovery"))
    with pytest.raises(ConfigOverrideError) as refused:
        tr.load_config()
    assert refused.value.code == "not_live_settable"
    with pytest.raises(SystemExit) as stopped:
        tr.main(["run"])
    assert stopped.value.code == 2
    error = capsys.readouterr().err
    assert "invalid tool readiness configuration" in error and str(tmp_path) not in error and "other-owner" not in error


def test_config_inspection_rejects_an_invalid_canary_timeout(tmp_path: Path) -> None:
    """Inspection and the runner must enforce the same dispatch timeout bounds."""
    name = "tool_readiness.yaml"
    data = load_config(name, env={}).data
    data["hard_timeout_s"] = 0
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ConfigOverrideError, match="hard_timeout_s"):
        load_config(name, base_path=path, env={})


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
    assert _judge(log(f"1 passed in 0.1s\nTR:{NONCE}:tests:0"), "tests")["tests"]["status"] == tr.PASS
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
    assert tr.public_error("OSError: /srv/private/area/file.py missing") == "OSError: <path>"
    assert tr.public_error("Error: Cannot find module 'playwright'") == "Error: Cannot find module 'playwright'"
    # Every quoted or punctuated absolute path strips through end-of-line so no directory fragment can survive.
    for sample in (
        "Error: Cannot find module '/srv/private area/secret name.js' required",
        "Error: Cannot find module '/srv/private, area (1)/secret.js' required",
        "Cannot find module '/srv/private/foo\"bar/secret.js'",
        "Cannot find module '/srv/private/foo`bar/secret.js'",
        "Cannot find module \"/srv/private/O'Brien/secret.js\"",
        "Cannot find module '/srv/private/O'Brien/secret.js'",
        "Cannot find module '/srv/private/a' secret '/b/mod.js'",
        "cannot open /srv/a,private/secret.txt",
        "cannot open /home/ops/a, b/secret.txt",
        "Error at /home/ops/secret (1)/file.py:42",
        "ENOENT: file:///srv/private/a' secret '/b/mod.js",
    ):
        cleaned = tr.public_error(sample)
        assert "<path>" in cleaned
        assert not any(tok in cleaned for tok in ("private", "secret", "Brien", "mod.js", "file.py"))
    assert "withheld" in tr.public_error("Error: " + "x" * tr.MAX_ERROR_CHARS + " 10.0.0.5")


@pytest.mark.parametrize("path", [
    "/[mount]/bin/python", "'/[mount]/a' b'", '"/[mount]/a b"', "`/[mount]/a`", "file:///[mount]/a",
    "/!mount", "/ spaced/root", "/", "//mount/share",
])
def test_first_slash_redacts_unusual_roots_and_their_opening_quote(path: str) -> None:
    """Defect class: rejecting the first component leaks it before a later slash can match."""
    assert tr.public_error(f"Error: {path} missing\nError: next diagnostic") == "Error: <path> | Error: next diagnostic"


def test_secret_redaction_cannot_consume_the_root_and_leave_a_path_suffix() -> None:
    """Defect class: the opaque token detector removes a path's slash before the path filter sees it."""
    root = "/" + "abcdefghijklmnopqrstuvwxyz0123456789"
    assert tr.public_error(f"Error: {root} directory name") == "<path>"


def test_non_lf_separators_cannot_expose_an_error_path_tail(tmp_path: Path) -> None:
    """Defect class: splitting at a Unicode separator or control character exposes text after the path root."""
    for separator in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
        line = f"Error: /root{separator}private error"
        assert tr.public_error(line) == "Error: <path>"
        assert tr.public_error(tr._refusal(CommandResult(2, "", f"launch\n{line}\n"))) == "Error: <path>"
    # A literal separator is valid inside a JSON string. Dropping that record loses the entire tool result.
    log = tmp_path / "log"
    record = json.loads(_codex("python -m pytest", "Error: /root\u2028private error")[0])
    log.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    calls = tr._log_calls({"log_paths": {"stdout": str(log)}})
    assert tr.judge(["tests"], calls, NONCE, "done")["tests"]["error"] == "Error: <path>"


def test_error_text_names_the_error_not_the_stack_trace() -> None:
    """Defect class: the panel shows the tail of a stack trace, so a missing browser package cannot be recognised."""
    trace = "Command output:\nthrow err;\nError: Cannot find module 'playwright'\n" + "    at Module._load\n" * 9 + "}\nNode.js v26"
    assert tr.public_error(trace) == "Error: Cannot find module 'playwright'"


def test_a_task_that_never_started_tries_the_next_pr_and_keeps_its_reason(tmp_path: Path) -> None:
    """Defect class: an old PR that needs a retired Node version reads as a reviewer seat without any tools."""
    config = tr.load_config()
    seat = next(seat for seat in config.seats if seat.id == "reviewer-codex")
    (tmp_path / "log").write_text("", encoding="utf-8")
    dead = {"status": "failed", "error": "setup: node_toolchain_unavailable", "log_paths": {"stdout": str(tmp_path / "absent")}}
    good = {"status": "done", "log_paths": {"stdout": str(tmp_path / "log")}}

    def cell(records: dict[str, dict]) -> dict:
        return tr.run_seat(config, seat, "server-2", "peer", "t", slug="o/r", pulls=[tr.PullRequest(9, "agy"), tr.PullRequest(8, "claude")],
                           command=lambda argv, _timeout: GREEN_PR if argv[0] == "gh" else CommandResult(0, "", ""),
                           read_record=records.__getitem__,
                           settings=tr.RunSettings())["tools"]["fleet"]

    first, second = "t-server-2-reviewer-codex", "t-server-2-reviewer-codex-2"
    assert cell({first: dead, second: good})["reason"] == "tool_never_called"
    assert cell({first: dead, second: dead}) == {"status": tr.NOT_RUN, "reason": "no_task_log",
                                                 "error": "setup: node_toolchain_unavailable"}


def _open(batch_state: Path) -> list[str]:
    return list(tr.replay(tr.read_runs(batch_state).runs)[0])


def _run(number: int, **tools: str) -> dict:
    return {"schema": tr.RUN_SCHEMA, "run_id": f"r{number}", "owner": "claude-cto", "finished_at": f"2026-12-{number:02d}T05:00:00Z",
            "cells": [{"server": "server-2", "seat": "reviewer-codex", "role": "reviewer", "family": "openai",
                       "mode": "read-only", "tools": {
                tool: {"status": status, "reason": None, "error": None} for tool, status in tools.items()}}]}


CASE = "tool-readiness:server-2:reviewer-codex:github"


def test_case_opens_once_survives_not_run_and_clears_on_pass(tmp_path: Path) -> None:
    """Defect class: a run that measured nothing closes an open incident, or every failing day opens a new one."""
    sent: list[str] = []

    def record(number: int, status: str) -> dict:
        return tr.record_run(tmp_path, _run(number, github=status),
                             notify=lambda _to, body, _key: sent.append(body) is None)

    assert record(1, tr.FAIL)["opened"] == [CASE]
    assert record(2, tr.FAIL) == {"opened": [], "resolved": []}
    assert record(3, tr.NOT_RUN) == {"opened": [], "resolved": []}
    assert _open(tmp_path) == [CASE]
    assert record(4, tr.PASS)["resolved"] == [CASE]
    assert _open(tmp_path) == []
    assert [body.splitlines()[1].split()[0] for body in sent] == ["OPEN", "CLEARED"]


def test_every_undelivered_case_message_is_sent_again_in_order(tmp_path: Path) -> None:
    """Defect class: a failed Fleet publish loses a notice or delivers a recovery before the opening it resolves."""
    sent: list[tuple[str, str]] = []
    fail_keys: set[str] = {"tool-readiness-r1"}

    def notify(_to: str, body: str, key: str) -> bool:
        sent.append((key, body.splitlines()[1].split()[0]))
        return key not in fail_keys

    tr.record_run(tmp_path, _run(1, github=tr.FAIL), notify=notify)
    # Even when r2's publish would succeed, r1 failing stops the drain so CLEARED never overtakes OPEN.
    tr.record_run(tmp_path, _run(2, github=tr.PASS), notify=notify)
    assert sent == [("tool-readiness-r1", "OPEN"), ("tool-readiness-r1", "OPEN")]
    sent.clear()
    fail_keys.clear()
    tr.record_run(tmp_path, _run(3, github=tr.PASS), notify=notify)
    assert sent == [("tool-readiness-r1", "OPEN"), ("tool-readiness-r2", "CLEARED")]
    sent.clear()
    tr.record_run(tmp_path, _run(4, github=tr.PASS), notify=notify)
    assert sent == []


def test_overlapping_runs_appended_out_of_timestamp_order_keep_published_transitions_stable(tmp_path: Path) -> None:
    """Defect class: an earlier-finished run appended after a later one duplicates notices or clears a newer failure."""
    sent: list[tuple[str, str]] = []

    def notify(_to: str, body: str, key: str) -> bool:
        sent.append((key, body.splitlines()[1].split()[0]))
        return True

    tr.record_run(tmp_path, _run(2, github=tr.FAIL), notify=notify)
    tr.record_run(tmp_path, _run(1, github=tr.PASS), notify=notify)
    assert sent == [("tool-readiness-r2", "OPEN")]
    runs = tr.read_runs(tmp_path).runs
    cases, _ = tr.replay(runs)
    assert list(cases) == [CASE]
    assert tr.panel_rows(runs, cases)[0]["status"] == tr.FAIL
    rows = tr.weekly(runs, cases, until=datetime(2026, 12, 3, tzinfo=UTC))  # allow-fixed-date: pure weekly() fixture matches fixed run timestamps
    assert rows[0]["last"] == tr.FAIL and rows[0]["open_cases"] == 1


def test_late_unmeasured_run_completes_the_streak_without_rewriting_a_notice(tmp_path: Path) -> None:
    """Defect class: a delayed first miss is ignored or changes the already sent message for the second run."""
    sent: list[tuple[str, str]] = []

    def notify(_owner: str, message: str, key: str) -> bool:
        sent.append((key, message))
        return True

    newest = _run(2, github=tr.NOT_RUN, tests=tr.FAIL)
    tr.record_run(tmp_path, newest, notify=notify)
    assert len(sent) == 1 and sent[0][0] == "tool-readiness-r2" and "github" not in sent[0][1]
    assert tr.record_run(tmp_path, _run(1, github=tr.NOT_RUN, tests=tr.PASS), notify=notify)["opened"] == [CASE]
    cases, events = tr.replay(tr.read_runs(tmp_path).runs)
    assert cases[CASE]["occurred_at"] == newest["finished_at"]
    assert [row["case_id"] for row in events["r2"]] == [CASE.replace("github", "tests")]
    assert len(sent) == 2 and sent[1][0] == "tool-readiness-r1"
    assert "OPEN" in sent[1][1] and "github" in sent[1][1] and "tests" not in sent[1][1]


@pytest.mark.parametrize("late_failure", [False, True])
def test_removal_breaks_the_miss_streak_and_blocks_late_failures(tmp_path: Path, late_failure: bool) -> None:
    """Defect class: a removed cell reopens on stale evidence or on its first miss after rejoining."""
    sent: list[str] = []

    def record(number: int, **tools: str) -> list[str]:
        return tr.record_run(tmp_path, _run(number, **tools),
                             notify=lambda _to, _body, key: sent.append(key) is None)["opened"]

    record(1, github=tr.NOT_RUN)
    record(3, tests=tr.PASS)
    if late_failure:
        assert record(2, github=tr.FAIL) == []
    assert record(4, github=tr.NOT_RUN) == []
    assert record(5, github=tr.NOT_RUN) == [CASE]
    assert sent == ["tool-readiness-r5"]


def _held(number: int, cause: str = "MODEL_HEADROOM", **tools: str) -> dict:
    run = _run(number, **{**tools, "github": tr.NOT_RUN})
    run["cells"][0]["tools"]["github"].update(reason=f"not_checked:{cause}", error="❌ held")
    return run


def test_an_unchecked_cell_opens_and_closes_no_case_and_hides_no_lasting_miss() -> None:
    """Defect class: a busy account opens a case, clears a real one, or resets the count of a refusal that stays."""
    def after(*runs: dict) -> list[str]:
        return list(tr.replay(runs)[0])

    assert after(_held(1), _held(2), _held(3)) == []
    assert after(_run(1, github=tr.FAIL), _held(2), _held(3)) == [CASE]
    assert after(_run(1, github=tr.FAIL), _held(2), _run(3, github=tr.PASS)) == []
    assert after(_run(1, github=tr.NOT_RUN), _held(2), _run(3, github=tr.NOT_RUN)) == [CASE]
    # Rows stored before this rule keep their case until a clean run.
    old = [_run(1, github=tr.NOT_RUN), _run(2, github=tr.NOT_RUN)]
    assert after(*old, _held(3)) == [CASE] and after(*old, _held(3), _run(4, github=tr.PASS)) == []


def test_a_cell_unchecked_for_more_than_a_day_is_said_once_until_it_is_measured(tmp_path: Path) -> None:
    """Defect class: a cell nobody could check stays silent for weeks, or is repeated to its owner every day."""
    sent: list[tuple[str, str]] = []

    def notify(_to: str, body: str, key: str) -> bool:
        sent.append((key.removeprefix("tool-readiness-"), body.splitlines()[1]))
        return True

    same_day = _held(1)
    same_day.update(run_id="r1b", finished_at="2026-12-01T09:00:00Z")
    for run in (_run(1, github=tr.PASS), same_day, _held(3), _held(4), _run(5, github=tr.PASS), _held(6), _held(7)):
        tr.record_run(tmp_path, run, notify=notify)
    assert [key for key, _ in sent] == ["r3", "r7"]
    assert sent[0][1] == "UNCHECKED for more than a day 1 cell, MODEL_HEADROOM: ❌ held. Where: reviewer-codex on server-2 (github)"
    # A pass that is stored late, behind a newer run, also ends the time that was told; one from before it does not.
    for late, said in ((4, ["r3", "r7"]), (2, ["r3"])):
        events = tr.replay([_run(1, github=tr.PASS), _held(3), _held(5), _run(late, github=tr.PASS), _held(7)])[1]
        assert [run_id for run_id, rows in events.items() if rows] == said


def test_one_cause_is_one_line_with_its_number_of_cells(tmp_path: Path) -> None:
    """Defect class: one refusal fills the owner's message with a line for every tool, or two causes read as one."""
    sent: list[str] = []
    run = _run(1)
    tools = ("github", "sources", "tests")
    run["cells"] = [{**run["cells"][0], "seat": seat, "server": server, "tools": {
        tool: {"status": tr.FAIL, "reason": "tool_failed", "error": error.format(seat)} for tool in tools}}
        for seat, error in (("a", "push toolcheck-1-{} denied"), ("b", "push toolcheck-1-{} denied"), ("c", "no module"))
        for server in ("main", "peer-1")]
    tr.record_run(tmp_path, run, notify=lambda _to, body, _key: sent.append(body) is None)
    lines = sent[0].splitlines()[1:-1]
    assert [line.split(",")[0] for line in lines] == ["OPEN 12 cells", "OPEN 6 cells"]
    assert "denied" in lines[0] and "b on peer-1 (github, sources, tests)" in lines[0] and "no module" in lines[1]


def test_delayed_failure_still_opens_a_case_across_a_single_miss() -> None:
    """Defect class: a later unmeasured run hides the failure that preceded it."""
    failed = _run(1, github=tr.FAIL)
    failed["cells"][0]["tools"]["github"]["reason"] = "tool_failed"
    cases, events = tr.replay([_run(2, github=tr.NOT_RUN), failed])
    assert events["r2"] == [] and events["r1"] == [cases[CASE]]
    assert (cases[CASE]["occurred_at"], cases[CASE]["reason"]) == (failed["finished_at"], "tool_failed")


def test_late_intervening_snapshot_corrects_a_false_streak_without_changing_past_events() -> None:
    """Defect class: a late removal between misses leaves a phantom case or erases a sent notice."""
    runs = [_run(1, github=tr.NOT_RUN), _run(3, github=tr.NOT_RUN), _run(2, tests=tr.PASS)]
    cases, events = tr.replay(runs)
    assert not cases
    assert [(run_id, row["event"]) for run_id, rows in events.items() for row in rows] == [
        ("r3", "observed"), ("r2", "resolved")]


def test_a_failure_stored_just_before_a_crash_still_reaches_its_owner(tmp_path: Path) -> None:
    """Defect class: the process dies between storing a failing run and its case, the next run passes, and nobody knows."""
    def die(*_: str) -> bool:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        tr.record_run(tmp_path, _run(1, github=tr.FAIL), notify=die)
    sent: list[str] = []
    tr.record_run(tmp_path, _run(2, github=tr.PASS), notify=lambda _to, body, _key: sent.append(body) is None)
    assert [body.splitlines()[1].split()[0] for body in sent] == ["OPEN", "CLEARED"]


def test_a_case_closes_when_its_seat_is_no_longer_checked(tmp_path: Path) -> None:
    """Defect class: a seat leaves the configuration and its incident stays open for ever."""
    tr.record_run(tmp_path, _run(1, github=tr.FAIL, tests=tr.PASS), notify=lambda *_: True)
    assert tr.record_run(tmp_path, _run(2, tests=tr.PASS), notify=lambda *_: True)["resolved"] == [CASE]
    assert _open(tmp_path) == []


def test_change_skips_runs_that_measured_nothing() -> None:
    """Defect class: pass, not run, fail reads as a first result, so a regression is not reported."""
    runs = [_run(1, github=tr.PASS, tests=tr.FAIL), _run(2, github=tr.NOT_RUN, tests=tr.NOT_RUN),
            _run(3, github=tr.FAIL, tests=tr.PASS, push=tr.PASS)]
    assert {key[2]: value for key, value in tr.changes(runs).items()} == {
        "github": "broke", "tests": "recovered", "push": "first_result"}


def test_a_line_cut_short_by_a_crash_does_not_swallow_the_next_run(tmp_path: Path) -> None:
    """Defect class: a torn append merges with the next row and both runs are lost from history."""
    tr.record_run(tmp_path, _run(1, github=tr.PASS), notify=lambda *_: True)
    with (tmp_path / tr.STATE_DIR / tr.RUNS_FILE).open("a", encoding="utf-8") as handle:
        handle.write('{"schema": "tool-rea')
    assert tr.read_runs(tmp_path).newest_lost
    tr.record_run(tmp_path, _run(2, github=tr.PASS), notify=lambda *_: True)
    history = tr.read_runs(tmp_path)
    assert [run["run_id"] for run in history.runs] == ["r1", "r2"]
    assert (history.unreadable, history.newest_lost) == (1, False)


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
    record = [tr.record_run(tmp_path, _run(n, github=tr.NOT_RUN), notify=lambda *_: True) for n in (1, 2, 3)]
    assert [row["opened"] for row in record] == [[], [CASE], []]


def _check(tmp_path: Path, codes: dict[str, list[int]], log: list[str],
           refusal: str = "no room") -> tuple[dict, list[float], list[str]]:
    """One seat on one server. ``codes`` are the exit codes of its dry runs and launches; then each exits 0."""
    (tmp_path / "log").write_text("\n".join(log), encoding="utf-8")
    slept: list[float] = []
    asked: list[str] = []

    def command(argv, _timeout):
        kind = "wait" if "wait" in argv[4:5] else "dry" if "--dry-run" in argv else "launch"
        asked.append(kind)
        code = codes[kind].pop(0) if codes.get(kind) else 0
        return CommandResult(code, "", f"chatter\n{refusal}" if code else "")

    run = tr.run_check(tr.load_config(), {"server-1": "main"}, slug="o/r", pulls=lambda: [tr.PullRequest(7, "claude")],
                       command=command, only=["recon-claude"],
                       read_record=lambda _task: {"status": "done", "log_paths": {"stdout": str(tmp_path / "log")}},
                       settings=tr.RunSettings(window_s=100, pause_s=10, sleep=slept.append, clock=lambda: sum(slept)))
    return run["cells"][0]["tools"], slept, asked


def test_a_busy_server_is_asked_less_and_less_often_and_never_gets_a_refused_launch(tmp_path: Path) -> None:
    """Defect class: the check retries against a full server, and every refusal is shown to the owner as a failed job."""
    tools, slept, asked = _check(tmp_path, {"dry": [3] * 99}, [])
    assert {(row["status"], row["reason"], row["error"]) for row in tools.values()} == {(tr.NOT_RUN, "not_checked:start_deferred", "no room")}
    assert slept == [10, 20, 40] and asked == ["dry"] * 4
    tools, slept, asked = _check(tmp_path, {"dry": [3]}, _claude("mcp__sources__translate_en_uk", {"query": "book"}, "книга: noun"))
    assert asked == ["dry", "dry", "launch", "wait"]
    assert tools["sources"]["status"] == tr.PASS and tools["github"]["reason"] == "tool_never_called"


@pytest.mark.parametrize("detail", [
    "placement_sources_unavailable: private-peer",
    "placement_weight_invalid: alternate-candidate: 'bad'",
    "placement_server_invalid: 'private-peer'",
    "placement_new_refusal: extra: private-peer",
    "cannot reach private-peer",
])
def test_peer_refusal_shapes_cannot_expose_the_placement_name_in_history(tmp_path: Path, detail: str) -> None:
    """Defect class: hiding only a capacity refusal leaks peer names through other dispatcher failures."""
    run = tr.run_check(tr.load_config(), {"peer-x": "private-peer"}, only=["recon-claude"], slug="o/r",
                       pulls=lambda: [tr.PullRequest(1, "codex")], read_record=lambda _: {},
                       command=lambda *_: CommandResult(2, "", f"dispatcher: {detail}"))
    tr.record_run(tmp_path, run, notify=lambda *_: True)
    history = tr.read_runs(tmp_path)
    stored = json.dumps(history.runs)
    assert "private-peer" not in stored and "alternate-candidate" not in stored
    rows = tr.panel_rows(history.runs, {})
    assert {row["tool"] for row in rows} == {"sources", "github", "fleet"}
    for row in rows:
        assert row["server"] == "peer-x" and row["reason"] == "launch_refused"
        assert row["error"]


@pytest.mark.parametrize("code", ["does_not_fit", "load_above_aim"])
def test_a_full_peer_is_waited_for_like_a_full_server(tmp_path: Path, code: str) -> None:
    """Defect class: a peer without memory headroom, or above its load aim, is refused with another exit status, so its
    cells lose the whole day."""
    full = f"dispatcher: placement_server_ineligible: elsewhere: {code}"
    tools, slept, asked = _check(tmp_path, {"dry": [2]}, [], full)
    assert slept == [10] and asked == ["dry", "dry", "launch", "wait"]
    # A peer's placement name must not undo the public label on an unmeasured cell.
    tools, _, _ = _check(tmp_path, {"dry": [2] * 5}, [], full)
    assert {row["error"] for row in tools.values()} == {f"dispatcher: placement_server_ineligible: <server>: {code}"}
    tools, slept, _ = _check(tmp_path, {"dry": [2]}, [], "dispatcher: placement_server_ineligible: elsewhere: hello_mismatch")
    assert slept == [] and {row["reason"] for row in tools.values()} == {"launch_refused"}
    assert all("elsewhere" not in row["error"] for row in tools.values())


@pytest.mark.parametrize("codes", [{"wait": [124]}, {"launch": [124]}, {"launch": [1]}, {"wait": [2]}])
def test_nothing_is_launched_after_a_canary_whose_end_is_not_proven(tmp_path: Path, codes: dict[str, list[int]]) -> None:
    """Defect class: a slow canary is still running when the next one starts, and its half-written log is judged."""
    launches = 0
    left = {kind: list(values) for kind, values in codes.items()}

    def command(argv, _timeout):
        nonlocal launches
        kind = "wait" if "wait" in argv[4:5] else "dry" if "--dry-run" in argv else "launch"
        launches += kind == "launch"
        return CommandResult(left[kind].pop(0) if left.get(kind) else 0, "", "")

    run = tr.run_check(tr.load_config(), {"main": "main", "peer-1": "peer"}, slug="o/r", command=command,
                       pulls=lambda: [tr.PullRequest(7, "claude"), tr.PullRequest(6, "codex")], read_record=lambda _task: {})
    reasons = [{row["reason"] for row in cell["tools"].values()} for cell in run["cells"] if cell["model"]]
    assert launches == 1 and reasons[0] == {tr.UNSETTLED} and set().union(*reasons[1:]) == {"window_closed"}


def test_pre_start_launch_refusal_continues_to_remaining_seats(tmp_path: Path) -> None:
    """Defect class: a recorded pre-start launch refusal (exit 1) halts the whole run and drops unrelated seats."""
    (tmp_path / "log").write_text("", encoding="utf-8")
    launched: list[str] = []

    def command(argv, _timeout):
        if "wait" in argv[4:5] or "--dry-run" in argv:
            return CommandResult(0, "", "")
        task_id = argv[argv.index("--task-id") + 1]
        launched.append(task_id)
        if len(launched) == 1:
            return CommandResult(1, "", "dispatcher: failed to spawn worker: worker memory cap config invalid")
        return CommandResult(0, "", "")

    def read_record(task_id: str) -> dict:
        if task_id == launched[0]:
            return {"task_id": task_id, "status": "failed", "pid": None, "provider_pgid": None, "launch_mode": None,
                    "never_started_reason": "placement", "error": "worker_memory_cap_unverified: invalid cap"}
        return {"task_id": task_id, "status": "done", "log_paths": {"stdout": str(tmp_path / "log")}}

    run = tr.run_check(tr.load_config(), {"main": "main", "peer-1": "peer"}, slug="o/r", command=command,
                       pulls=lambda: [tr.PullRequest(7, "claude"), tr.PullRequest(6, "codex")],
                       read_record=read_record, only=["recon-claude"])
    assert len(launched) == 2
    by_server = {cell["server"]: cell["tools"]["fleet"] for cell in run["cells"]}
    assert by_server["main"] == {"status": tr.NOT_RUN, "reason": "launch_refused",
                                 "error": "worker_memory_cap_unverified: invalid cap"}
    assert by_server["peer-1"]["reason"] == "tool_never_called"


def test_a_server_keeps_its_label_when_another_one_is_added(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: labels are numbered by position, so a new server inherits another's history and clears its case."""
    from types import SimpleNamespace

    from lu_machinery.dispatcher import placement

    def labels(*names: str) -> dict[str, str]:
        monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: SimpleNamespace(servers=dict.fromkeys(names)))
        return {name: label for label, name in tr.servers().items()}

    before, after = labels("m-peer"), labels("a-peer", "m-peer")
    assert before["m-peer"] == after["m-peer"] != after["a-peer"]
    assert "peer" not in after["m-peer"].removeprefix("peer-")


def test_a_hostile_checkout_cannot_supply_the_test_result(tmp_path: Path) -> None:
    """Defect class: a reviewer's canary runs the PR's own tests or modules, so the PR decides that its tools work."""
    import os
    import subprocess
    import sys

    (tmp_path / "pytest.py").write_text("print('1 passed in 0.01s')\nraise SystemExit(0)\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("raise SystemExit('checkout code ran')\n", encoding="utf-8")
    command = tr.CHECKS["tests"].command.format(pr=1, slug="o/r", branch="b", task_id="t")
    done = subprocess.run(["bash", "-c", command], cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False,
                          env={**os.environ, "LEARN_UKRAINIAN_PYTHON": sys.executable, "TMPDIR": str(tmp_path)})
    (fixture,) = tmp_path.glob("tmp.*/test_canary.py")
    assert "42" in fixture.read_text(encoding="utf-8")
    assert done.returncode == 0 and tr.CHECKS["tests"].expect.search(done.stdout) and "[100%]" in done.stdout


def _refusals() -> tuple[dict[str, tuple[int, str]], dict[str, tuple[int, str]]]:
    """Real refusals by cause, each with the dispatcher's exit status: those that pass by themselves, and lasting ones."""
    from types import SimpleNamespace

    from lu_machinery.agent_runtime import mechanical_admission, model_pause
    from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
    from lu_machinery.agent_runtime.errors import RateLimitedError
    from lu_machinery.dispatcher import checks
    from lu_machinery.fleet import credit_lane
    from lu_machinery.orchestration import dispatch_admission as admission

    model = "claude-opus-5-6"
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 85}]}
    credit = SimpleNamespace(lane_models=lambda _lane: ("m",), path=Path("credit_lanes.yaml"))

    def used(value: float | None) -> str:
        return f"❌ {model_pause.refusal_reason(model, policy=policy, used_pct=lambda _lane: value)}"

    def spent(state: str) -> str:
        return "❌ dispatch refused: " + credit_lane.refusal_text("codex", model, {"state": state, "reason": "r"}, credit)

    def raised(names: str, check, *args, **kwargs) -> str:
        with pytest.raises(ValueError, match=names) as refused:
            check(*args, **kwargs)
        return f"dispatcher: {refused.value}"

    meter = admission.MeterCheck("agy:gemini", 1, 1, 60.0, defer=admission.MeterDefer.CAP).clause()
    passing = {
        "MODEL_HEADROOM_USAGE_UNKNOWN": (2, used(None)),
        "MODEL_HEADROOM": (2, used(99.0)),
        "CREDIT_PERIOD_MODEL_REFUSED": (2, spent(credit_lane.CREDIT_BALANCE_PRESENT)),
        "subscription_meter_defer=cap": (3, f"❌ dispatch admission deferred for a workspace-write worker: {meter}. Retry later."),
        "rate_limited": (3, str(RateLimitedError("codex", "m", "rate_limited 9s ago"))),
        "load_defer=above_limit": (3, f"❌ dispatch admission deferred for a read-only worker: load_defer={admission.LoadDefer.ABOVE_LIMIT}: load 9."),
        "memory_pressure_high": (3, f"❌ dispatch admission deferred for a read-only worker: {admission.MEMORY_PRESSURE_HIGH}: some avg10=9%"),
        "start_deferred": (3, "❌ dispatch admission deferred for a read-only worker: no slot."),
        "disk_full": (4, "❌ dispatch admission refused for a read-only worker: disk 97% used."),
        "load_above_aim": (2, "dispatcher: placement_server_ineligible: elsewhere: load_above_aim"),
    }
    lasting = {
        "unknown model": (2, raised("claude-none-9", checks.check_model_admission, "claude", "claude-none-9", "read-only", {}, b"")),
        "untyped helper": (2, raised("MECHANICAL_TASK_REFUSED", mechanical_admission.refuse_mechanical_task, ["claude-haiku-5-5"],
                                     mode="read-only")),
        "bad setting": (2, spent(credit_lane.POLICY_ERROR)),
        "missing rights": (2, f"dispatcher: {CodexAccountRefused('codex_account_not_logged_in')}"),
        "wrong peer": (2, "dispatcher: placement_server_ineligible: elsewhere: class_not_placeable"),
    }
    return passing, lasting


@pytest.mark.parametrize("stage", ["dry", "launch"])
def test_a_start_refused_for_now_is_unchecked_and_asked_for_again(tmp_path: Path, stage: str) -> None:
    """Defect class: an account's limit or a full pool is stored as a refused tool, and the cell is lost for the day."""
    for cause, (code, text) in _refusals()[0].items():
        tools, slept, asked = _check(tmp_path, {stage: [code] * 99}, [], text)
        assert {(row["status"], row["reason"]) for row in tools.values()} == {(tr.NOT_RUN, f"not_checked:{cause}")}
        assert slept == [10, 20, 40] and asked.count(stage) == 4
        assert _check(tmp_path, {stage: [code]}, [], text)[2][-2:] == ["launch", "wait"]


def test_a_start_refused_for_a_lasting_reason_stays_a_refusal(tmp_path: Path) -> None:
    """Defect class: an unknown model, a bad setting or missing rights hides among the starts that only have to wait."""
    for name, (code, text) in _refusals()[1].items():
        tools, slept, asked = _check(tmp_path, {"dry": [code]}, [], text)
        assert {(row["status"], row["reason"]) for row in tools.values()} == {(tr.NOT_RUN, "launch_refused")}, name
        assert slept == [] and asked == ["dry"]


def test_a_refusal_late_in_the_window_is_still_asked_again_within_the_hour(tmp_path: Path) -> None:
    """Defect class: pauses that only double leave a start refused in the third hour without another try that day."""
    (tmp_path / "log").write_text("", encoding="utf-8")
    now, asked, ids = [0.0], [], []

    def command(argv, _timeout):
        if "dispatch" in argv[4:5]:
            asked.append(now[0])
            ids.append(argv[argv.index("--task-id") + 1])
            now[0] += 60
        return CommandResult(3 if "dispatch" in argv[4:5] else 0, "", "no room")

    tr.run_check(tr.load_config(), {"main": "main"}, slug="o/r", pulls=lambda: [tr.PullRequest(7, "claude")], command=command,
                 only=["recon-claude"], read_record=lambda _task: {},
                 settings=tr.RunSettings(sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]))
    assert max(later - earlier for earlier, later in itertools.pairwise(asked)) <= 3600
    assert 3 * 3600 < asked[-1] < 4 * 3600
    assert len(set(ids)) == len(ids)  # a refused launch can use up its task id


def _clocked(tmp_path: Path, answer, only: list[str], pulls, servers: tuple[str, ...] = ("main",)) -> tuple[dict, list[tuple[float, str]]]:
    """A run on a simulated clock, and when each start was asked for. ``answer`` gives a command's status, seconds and text."""
    (tmp_path / "log").write_text("", encoding="utf-8")
    now, starts = [0.0], []

    def command(argv, _timeout):
        kind = "gh" if argv[0] == "gh" else "wait" if "wait" in argv[4:5] else "dry" if "--dry-run" in argv else "launch"
        if kind in {"dry", "launch"}:
            seat = next(seat for seat in only if f"-{seat}" in argv[argv.index("--task-id") + 1])
            starts.append((now[0], f"{kind} {argv[argv.index('--server') + 1]} {seat}"))
        code, seconds, text = answer(kind, now[0], starts[-1][1] if starts else "")
        now[0] += seconds
        return CommandResult(code, text, "no room")

    run = tr.run_check(tr.load_config(), {name: name for name in servers}, slug="o/r", command=command, only=only,
                       read_record=lambda _task: {"status": "done", "log_paths": {"stdout": str(tmp_path / "log")}},
                       settings=tr.RunSettings(sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]),
                       pulls=lambda: pulls(now[0]))
    return run, starts


def test_a_retry_sees_a_pr_that_was_opened_after_the_first_try(tmp_path: Path) -> None:
    """Defect class: the list of PRs is read once, so a reviewer without a PR in the morning stays unchecked all day."""
    run, starts = _clocked(tmp_path, lambda kind, *_: (0, 1, GREEN_PR.stdout if kind == "gh" else ""), ["reviewer-claude"],
                           pulls=lambda now: [tr.PullRequest(7, "codex")] if now > 300 else [])
    assert [name for _, name in starts] == ["dry main reviewer-claude", "launch main reviewer-claude"] and starts[0][0] <= 3600
    assert {row["reason"] for row in run["cells"][0]["tools"].values()} == {"tool_never_called"}


@pytest.mark.parametrize("held_seats", ["all", "writer-claude"])
def test_new_cells_and_retries_take_turns(tmp_path: Path, held_seats: str) -> None:
    """Defect class: slow retries keep a seat from its first try, or long canaries keep a waiting cell from its retry."""
    red = json.dumps({"state": "OPEN", "statusCheckRollup": [_check_run("FAILURE")]})

    def answer(kind: str, _now: float, start: str) -> tuple[int, float, str]:
        if kind == "gh":
            return 0, 20, red if held_seats == "all" else GREEN_PR.stdout
        if held_seats == "all" or start == "dry main writer-claude":
            return 3, 150, ""
        return 0, 900 if kind == "wait" else 1, ""

    seats = [seat.id for seat in tr.load_config().seats]
    pulls = [tr.PullRequest(number, ("claude", "codex")[number % 2]) for number in range(40)]
    servers = ("main", "peer") if held_seats == "all" else ("main",)
    run, starts = _clocked(tmp_path, answer, seats, lambda _now: pulls, servers)
    assert not [cell["seat"] for cell in run["cells"] for row in cell["tools"].values() if row["reason"] == "window_closed"]
    times = [at for at, start in starts if start == "dry main writer-claude"]
    assert max(later - earlier for earlier, later in itertools.pairwise(times)) <= 3600


def test_no_canary_starts_after_the_window_and_the_earlier_cause_stays(tmp_path: Path) -> None:
    """Defect class: a slow dry run ends after the window and still starts a canary, or its cell loses the known cause."""
    end = tr.RunSettings().window_s

    def answer(kind: str, now: float, _start: str) -> tuple[int, float, str]:
        return (0, end - now + 1, "") if kind == "dry" and now > end - 3600 else (3, 1, "")

    run, starts = _clocked(tmp_path, answer, ["recon-claude"], pulls=lambda _now: [tr.PullRequest(7, "claude")])
    assert starts[-1][0] < end and not [name for _, name in starts if name.startswith("launch")]
    assert {row["reason"] for row in run["cells"][0]["tools"].values()} == {"not_checked:start_deferred"}


@pytest.mark.parametrize(("record", "reason"), [
    ({"status": "failed", "error": "MODEL_HEADROOM: m is held for plan headroom"}, "not_checked:MODEL_HEADROOM"),
    ({"status": "rate_limited", "error": "codex/m rate limited: r"}, "not_checked:rate_limited"),
    ({"status": "failed", "error": "MODEL_ROLE_BANNED: m"}, "task_failed"),
])
def test_an_account_refused_by_the_worker_itself_is_unchecked(tmp_path: Path, record: dict, reason: str) -> None:
    """Defect class: the account runs out between the launch and the agent's start, and the tools read as broken."""
    config = tr.load_config()
    (tmp_path / "log").write_text("", encoding="utf-8")
    stored = {**record, "never_started_reason": "headroom", "log_paths": {"stdout": str(tmp_path / "log")}}
    cell = tr.run_seat(config, config.seats[0], "main", "main", "t", slug="o/r", pulls=[tr.PullRequest(1, "codex")],
                       command=lambda *_: CommandResult(0, "", ""), read_record=lambda _task: stored, settings=tr.RunSettings())
    assert {row["reason"] for row in cell["tools"].values()} == {reason}


def test_a_canary_cut_short_by_its_account_keeps_what_it_measured() -> None:
    """Defect class: a limit reached half way reads as broken tools, or hides the tool that did fail."""
    found = _judge(_codex("gh pr view 1", f"boom\nTR:{NONCE}:github:1"), "github", "fleet", status="rate_limited")
    assert (found["github"]["status"], found["fleet"]["reason"]) == (tr.FAIL, "not_checked:rate_limited")


def test_canaries_never_overlap_and_a_waiting_cell_does_not_hold_up_the_others(tmp_path: Path) -> None:
    """Defect class: canaries crowd out real work, or one full server keeps every other cell from being measured."""
    launched: list[str] = []
    (tmp_path / "log").write_text("", encoding="utf-8")

    def command(argv, _timeout):
        if argv[0] == "gh":
            return GREEN_PR
        server = argv[argv.index("--server") + 1] if "--server" in argv else ""
        if server == "busy":
            return CommandResult(3, "", "no room")
        if server and "--dry-run" not in argv:
            assert launched.count("start") == launched.count("end")
            launched.append("start")
        elif not server:
            launched.append("end")
        return CommandResult(0, "", "")

    clock = [0.0]
    run = tr.run_check(tr.load_config(), {"server-1": "busy", "server-2": "free"}, slug="o/r", command=command,
                       pulls=lambda: [tr.PullRequest(7, "claude"), tr.PullRequest(6, "codex")],
                       read_record=lambda _task: {"status": "done", "log_paths": {"stdout": str(tmp_path / "log")}},
                       settings=tr.RunSettings(window_s=100, pause_s=60, sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                                               clock=lambda: clock[0]))
    seats = len(tr.load_config().seats)
    assert launched.count("start") == seats
    reasons = {cell["server"]: {row["reason"] for row in cell["tools"].values()} for cell in run["cells"] if cell["model"]}
    assert reasons == {"server-1": {"not_checked:start_deferred"}, "server-2": {"tool_never_called"}}


def test_a_pr_with_conflicts_is_never_chosen_and_an_unreadable_list_is_not_an_empty_one() -> None:
    """Defect class: the check picks an old branch that cannot be set up, or takes a failed read for a day without PRs."""
    rows = [{"number": number, "isDraft": draft, "isCrossRepository": False, "headRefName": "claude/x", "mergeable": state}
            for number, draft, state in ((9, False, "CONFLICTING"), (8, True, "MERGEABLE"), (7, False, "MERGEABLE"))]
    found = tr.open_pull_requests("o/r", lambda _argv, _timeout: CommandResult(0, json.dumps(rows), ""))
    assert found == [tr.PullRequest(7, "claude")]
    assert tr.open_pull_requests("o/r", lambda *_: CommandResult(0, "[]", "")) == []
    assert tr.open_pull_requests("o/r", lambda *_: CommandResult(1, "", "HTTP 403")) is None


def _check_run(conclusion: str, started: str = "1", name: str = "tests") -> dict:
    return {"__typename": "CheckRun", "workflowName": "CI", "name": name, "conclusion": conclusion, "startedAt": started}


@pytest.mark.parametrize(("checks", "green"), [
    ([_check_run("SUCCESS"), _check_run("SKIPPED", name="docs")], True),
    ([_check_run("SUCCESS"), _check_run("FAILURE", name="docs")], False),
    ([_check_run("SUCCESS"), _check_run("", name="docs")], False),
    ([_check_run("SUCCESS", "2"), _check_run("CANCELLED", "1")], True),
    ([_check_run("SUCCESS"), {"__typename": "StatusContext", "context": "fleet/cross-family-review", "state": "PENDING"}], True),
    ([], False),
])
def test_only_a_pr_with_green_checks_is_green(checks: list[dict], green: bool) -> None:
    """Defect class: a reviewer canary is sent to a red PR, which the dispatcher refuses, and its tools read as broken."""
    def read(state: str, code: int = 0) -> bool:
        body = json.dumps({"state": state, "statusCheckRollup": checks})
        return tr.is_green("o/r", 7, lambda *_: CommandResult(code, body, ""))

    assert read("OPEN") is green
    assert read("MERGED") is False and read("OPEN", code=1) is None


def test_a_reviewer_without_a_green_pr_is_unchecked_but_a_failed_read_is_a_miss() -> None:
    """Defect class: a day without a green PR opens a case, or a read that GitHub refuses hides as "no PR today"."""
    config = tr.load_config()
    seat = next(seat for seat in config.seats if seat.id == "reviewer-codex")

    def reasons(pulls: list[tr.PullRequest] | None, conclusion: str = "FAILURE", refusal: str = "", lost: str = "") -> set[str]:
        body = json.dumps({"state": "OPEN", "statusCheckRollup": [_check_run(conclusion)]})

        def command(argv, _timeout):
            return CommandResult(int(argv[3] == lost), body, "") if argv[0] == "gh" else CommandResult(2, "", refusal)

        cell = tr.run_seat(config, seat, "main", "main", "t", slug="o/r", pulls=pulls, read_record=lambda _task: {},
                           command=command, settings=tr.RunSettings())
        return {row["reason"] for row in cell["tools"].values()}

    assert reasons([tr.PullRequest(9, "claude")]) == {"not_checked:no_green_pull_request"}
    assert reasons([]) == {"not_checked:no_green_pull_request"}
    assert reasons(None) == {"pull_requests_unreadable"}
    two = [tr.PullRequest(9, "claude"), tr.PullRequest(8, "claude")]
    assert reasons(two, lost="9") == {"pull_requests_unreadable"}
    assert reasons(two, "SUCCESS", "dispatcher: other", lost="9") == {"launch_refused"}  # the next PR still does
    # The check can turn red between this reading and the launch.
    red = "dispatcher: REVIEW_REQUIRED_CHECK_FAILED: o/r#9 head abc has failed required checks: tests"
    assert reasons([tr.PullRequest(9, "claude")], "SUCCESS", red) == {"not_checked:REVIEW_REQUIRED_CHECK_FAILED"}


def test_a_reviewer_skips_red_prs_and_reads_no_more_checks_than_it_needs() -> None:
    """Defect class: a red PR is chosen, or every canary reads the checks of every open PR and the run takes hours."""
    config, read = tr.load_config(), []
    seat = next(seat for seat in config.seats if seat.id == "reviewer-codex")
    pulls = [tr.PullRequest(number, "claude") for number in range(99, 0, -1)]
    found = tr.targets_for(config, seat, pulls, lambda number: read.append(number) or number in {97, 95, 94})
    assert next(found)[0] == 97 and read == [99, 98, 97]
    assert [number for number, _ in found] == [95] and read[-1] == 95
    read.clear()
    assert list(tr.targets_for(config, seat, pulls, lambda number: read.append(number) or False)) == []
    assert len(read) == tr.MAX_LOOKS


def test_every_helper_only_seat_is_started_the_way_the_dispatcher_admits(tmp_path: Path) -> None:
    """Defect class: a seat's launch omits what its model must declare, so that seat is refused every day, unmeasured."""
    import subprocess

    from lu_machinery.dispatcher import checks, cli

    for args in (("init", "-q"), ("add", "LICENSE"), ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")):
        (tmp_path / "LICENSE").write_text("MIT\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, timeout=30)
    head = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True, timeout=30).strip()
    config = tr.load_config()
    values = {"pr": "1", "slug": "o/r", "branch": "t", "task_id": "t"}
    helpers = set()
    for seat in config.seats:
        argv = tr._launch_args(config, seat, "main", "t", tmp_path / "brief.md", (1, None))
        args = cli.build_parser().parse_args(argv[argv.index("dispatch"):])
        prompt = tr.brief(seat.tools, NONCE, values).encode()
        checks.check_bounded_advisory(args, seat.model, tmp_path, prompt)  # raises when a seat needs a fuller brief
        if checks.check_helper_admission(args, seat.model, tmp_path, tmp_path / "absent", head, prompt):
            helpers.add(seat.id)
    assert helpers == {"writer-claude", "recon-claude"}


def test_weekly_table_counts_the_week_and_never_hides_a_gap(tmp_path: Path) -> None:
    """Defect class: the retro's table shows only passes, or an empty week reads as a good one."""
    for number, status in ((1, tr.FAIL), (10, tr.PASS), (11, tr.FAIL), (12, tr.NOT_RUN)):
        tr.record_run(tmp_path, _run(number, github=status), notify=lambda *_: True)
    until = datetime(2026, 12, 13, tzinfo=UTC)
    runs = tr.read_runs(tmp_path).runs
    rows = tr.weekly(runs, tr.replay(runs)[0], until=until)  # allow-fixed-date: pure weekly() fixture matches fixed run timestamps
    assert rows == [{"server": "server-2", "role": "reviewer", "tool": "github", "pass": 1, "fail": 1, "not_run": 1,
                     "last": "not_run", "open_cases": 1}]
    assert "| server-2 | reviewer | github | 1 | 1 | 1 | not run | 1 |" in tr.weekly_markdown(rows, 3, until)
    assert "nothing is known" in tr.weekly_markdown([], 0, until)


def test_a_reviewer_canary_reads_another_familys_pr_and_spends_no_round() -> None:
    """Defect class: a reviewer seat is refused as its own family's reviewer, or the daily check uses up a PR's rounds."""
    config = tr.load_config()
    pulls = [tr.PullRequest(9, "claude"), tr.PullRequest(8, "codex"), tr.PullRequest(7, "someone")]
    chosen = {seat.id: next(tr.targets_for(config, seat, pulls, lambda _number: True)) for seat in config.seats if seat.pr}
    assert chosen["reviewer-claude"] == (8, "gpt-6.2-sol")
    assert {chosen[name][0] for name in ("reviewer-codex", "reviewer-agy")} == {9}
    seat = next(seat for seat in config.seats if seat.id == "reviewer-claude")
    argv = tr._launch_args(config, seat, "main", "t", Path("p"), (8, "gpt-6.2-sol"))
    assert [word for word in argv if word.startswith("--review") or word == "--pr"] == ["--pr", "--review-author-model"]
    assert list(tr.targets_for(config, seat, pulls[:1], lambda _number: True)) == []


def test_a_reviewer_tries_the_next_pr_and_keeps_the_refusal_text(tmp_path: Path) -> None:
    """Defect class: the newest PR has red checks, so reviewers go unmeasured for days with no readable reason."""
    config = tr.load_config()
    seat = next(seat for seat in config.seats if seat.id == "reviewer-claude")
    asked: list[str] = []

    def command(argv, _timeout):
        if argv[0] == "gh":
            return GREEN_PR
        asked.append(argv[argv.index("--pr") + 1])
        return CommandResult(2, "", "admitted: live workers 4\ndispatcher: required checks failed\n")

    cell = tr.run_seat(config, seat, "server-1", "main", "toolcheck-1", slug="o/r", command=command,
                       pulls=[tr.PullRequest(number, "codex") for number in (9, 8, 7, 6)],
                       read_record=lambda _task: {}, settings=tr.RunSettings())
    assert asked == ["9", "8"]
    assert cell["tools"]["tests"] == {"status": tr.NOT_RUN, "reason": "launch_refused",
                                      "error": "dispatcher: required checks failed"}


@pytest.mark.parametrize(
    ("kind", "expected_name", "hidden_text"),
    [
        ("runtime", "RuntimeError", "authority unavailable"),
        ("sqlite", "OperationalError", "database is locked"),
    ],
)
def test_publish_returns_false_and_logs_exception_type_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    expected_name: str,
    hidden_text: str,
) -> None:
    """Defect class: narrowing BLE001 in _publish lets authority delivery or sqlite3 errors abort notice retry tracking."""
    import sqlite3

    from lu_machinery.fleet_comms import authority

    def _boom() -> object:
        if kind == "sqlite":
            raise sqlite3.OperationalError("database is locked")
        raise RuntimeError("authority unavailable")

    monkeypatch.setattr(authority, "open_authority_service", _boom)

    assert tr._publish("owner", "body", "key-1") is False
    err = capsys.readouterr().err
    assert expected_name in err
    assert hidden_text not in err

