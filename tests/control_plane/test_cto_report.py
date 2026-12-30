"""Regressions for unverified readings reaching CTO drafts."""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
import threading
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from lu_machinery.control_plane import cto_report

_NOW = 1797310800.0  # 2026-12-15T05:00:00Z
_TIMESTAMP = "2026-12-15T05:00:00Z"
_NONCE = "a" * 32
_HEAD = "b" * 40


@dataclass(frozen=True)
class ReadingCase:
    slot: str
    expected: str
    command: list[str]
    output: Any


_POOL_URL = "https://monitor.example/api/state/routing-budget?include_subscriptions=false"
_PR = ["gh", "pr", "view", "43", "--repo", "some/repo", "--json", "number,state,headRefOid"]
_RUN = ["gh", "run", "view", "124", "--repo", "some/repo", "--json", "databaseId,status,conclusion"]
_TASK = [sys.executable, "-I", "-m", "lu_machinery.dispatch", "status", "sample-task", "--run-nonce", _NONCE]
_SESSION = [sys.executable, "-I", "-m", "lu_machinery.lib.session_record", "get", "--session-id", "session-1"]
_TRACKER = [sys.executable, "-I", "-m", "lu_machinery.control_plane.driver_tracker", "show", "C-0123"]
_POOL_OUTPUT = {
    "generated_at": _TIMESTAMP,
    "diagnostics": {"stale": False, "data_age_s": 30, "stale_threshold_s": 900},
    "pools": {"pool:a": {"stale": False, "status": "cool", "pace_reason": "lasts_to_reset", "used_pct": 24.0}},
}
_PR_OUTPUT = {"number": 43, "state": "MERGED", "headRefOid": _HEAD}
_RUN_OUTPUT = {"databaseId": 124, "status": "completed", "conclusion": "success"}
_TASK_OUTPUT = {"task_id": "sample-task", "run_nonce": _NONCE, "status": "running"}
_SESSION_OUTPUT = {
    "session_id": "session-1",
    "observed_context_used_tokens": 3942,
    "actual_context_window_tokens": 10000,
    "observed_context_used_at_epoch": int(_NOW) - 1,
    "model_mismatch": False,
    "window_mismatch": False,
}
_CASES = [
    pytest.param(ReadingCase("utc", _TIMESTAMP, ["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], _TIMESTAMP), id="clock"),
    pytest.param(
        ReadingCase(
            "pool_pace pool:a",
            "lasts to reset",
            ["curl", "--disable", "-fsS", "--proto", "=http,https", "--max-filesize", "4194304", "--", _POOL_URL],
            _POOL_OUTPUT,
        ),
        id="pool-pace",
    ),
    pytest.param(ReadingCase("pr_state some/repo 43", "MERGED", _PR, _PR_OUTPUT), id="pull-request-state"),
    pytest.param(ReadingCase(f"task_status sample-task {_NONCE}", "running", _TASK, _TASK_OUTPUT), id="task-status"),
    pytest.param(ReadingCase("run_state some/repo 124", "completed (success)", _RUN, _RUN_OUTPUT), id="run-state"),
    pytest.param(ReadingCase("context session-1", "39.4%", _SESSION, _SESSION_OUTPUT), id="context-percentage"),
    pytest.param(ReadingCase("pr_id some/repo 43", "43", _PR, _PR_OUTPUT), id="pull-request-id"),
    pytest.param(ReadingCase("run_id some/repo 124", "124", _RUN, _RUN_OUTPUT), id="workflow-run-id"),
    pytest.param(ReadingCase("pr_head some/repo 43", _HEAD, _PR, _PR_OUTPUT), id="pull-request-head"),
    pytest.param(ReadingCase(f"task_id sample-task {_NONCE}", "sample-task", _TASK, _TASK_OUTPUT), id="task-id"),
    pytest.param(ReadingCase(f"task_nonce sample-task {_NONCE}", _NONCE, _TASK, _TASK_OUTPUT), id="task-nonce"),
    pytest.param(ReadingCase("session_id session-1", "session-1", _SESSION, _SESSION_OUTPUT), id="session-id"),
    pytest.param(ReadingCase("tracker_id C-0123", "C-0123", _TRACKER, {"id": "C-0123"}), id="tracker-id"),
]


def _template(slot: str) -> str:
    return f"State: {{{{{slot}}}}}\n"


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    monkeypatch.setenv("DELEGATE_MONITOR_API", "https://monitor.example")
    monkeypatch.setattr(cto_report.time, "time", lambda: _NOW)


def _reader(monkeypatch: pytest.MonkeyPatch, output: Any, *, failure: str = "", expected: list[str] | None = None):
    _configure(monkeypatch)
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if expected is not None:
            assert command == expected
        assert kwargs["capture_output"] and kwargs["check"] and kwargs["timeout"] > 0
        assert not kwargs.get("shell")
        if failure == "exit":
            raise subprocess.CalledProcessError(1, command, output="PRIVATE", stderr="PRIVATE")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if failure == "missing":
            raise FileNotFoundError(command[0])
        stdout = output if isinstance(output, str) else json.dumps(output)
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(cto_report.subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize("case", _CASES)
def test_unverified_claim_uses_live_read_and_keeps_command_outside_body(monkeypatch, case: ReadingCase) -> None:
    calls = _reader(monkeypatch, case.output, expected=case.command)
    result = cto_report.render(_template(case.slot))
    assert result == cto_report.RenderedDraft(
        f"State: {case.expected}\n",
        (cto_report.ReadingEvidence(case.slot, case.expected, shlex.join(case.command)),),
    )
    assert calls == [case.command]


@pytest.mark.parametrize("case", _CASES)
@pytest.mark.parametrize(
    ("output", "failure", "reason"),
    [
        ("", "", "missing_reading"),
        ("", "exit", "reader_failed"),
    ],
)
def test_unverified_claim_refuses_empty_or_failed_reader(monkeypatch, case, output, failure, reason) -> None:
    _reader(monkeypatch, output, failure=failure, expected=case.command)
    result = cto_report.render(_template(case.slot))
    assert result == cto_report.RefusedDraft(reason, case.slot.split()[0], shlex.join(case.command))


@pytest.mark.parametrize(
    ("slot", "output", "reason"),
    [
        ("utc", "2026-12-14T05:00:00Z", "stale_reading"),
        ("utc", "2026-02-31T05:00:00Z", "invalid_output"),
        ("pool_pace pool:a", {**_POOL_OUTPUT, "generated_at": "2026-12-14T05:00:00Z"}, "stale_reading"),
        ("pool_pace pool:a", {**_POOL_OUTPUT, "diagnostics": {"stale": True}}, "stale_reading"),
        (
            "pool_pace pool:a",
            {**_POOL_OUTPUT, "diagnostics": {"stale": False, "data_age_s": 920, "stale_threshold_s": 900}},
            "stale_reading",
        ),
        ("pool_pace pool:a", {**_POOL_OUTPUT, "pools": {"pool:a": {"stale": True, "status": "cool"}}}, "stale_reading"),
        (
            "pool_pace pool:a",
            {**_POOL_OUTPUT, "pools": {"pool:a": {"stale": False, "status": "unknown", "pace_reason": "no_reading"}}},
            "unknown_reading",
        ),
        ("pool_pace pool:missing", _POOL_OUTPUT, "missing_reading"),
        (
            "pool_pace pool:a",
            {**_POOL_OUTPUT, "pools": {"pool:a": {"stale": False, "status": "near_cap", "pace_reason": "conserve"}}},
            "missing_reading",
        ),
        (
            "pool_pace pool:a",
            {
                **_POOL_OUTPUT,
                "pools": {
                    "pool:a": {
                        "stale": False,
                        "status": "cool",
                        "pace_reason": "too_early_in_window",
                        "used_pct": 2.0,
                    },
                },
            },
            "unknown_reading",
        ),
        ("pr_state some/repo 43", {**_PR_OUTPUT, "state": "UNKNOWN"}, "unknown_reading"),
        ("pr_state some/repo 43", '{"number":43,"state":"OPEN","state":"MERGED"}', "invalid_output"),
        ("pr_state some/repo 43", '{"number":43,"state":"OPEN"}\n{}', "invalid_output"),
        ("pr_state some/repo 44", _PR_OUTPUT, "wrong_identity"),
        ("pr_head some/repo 43", {**_PR_OUTPUT, "headRefOid": _HEAD + "\n"}, "unknown_reading"),
        ("run_state some/repo 124", {"databaseId": 124, "status": "completed"}, "missing_reading"),
        ("run_state some/repo 124", {**_RUN_OUTPUT, "conclusion": "unknown"}, "unknown_reading"),
        ("run_id some/repo 125", _RUN_OUTPUT, "wrong_identity"),
        (f"task_status sample-task {_NONCE}", {**_TASK_OUTPUT, "status": "stale"}, "stale_reading"),
        (f"task_status sample-task {_NONCE}", {**_TASK_OUTPUT, "status": "unknown"}, "unknown_reading"),
        (f"task_nonce sample-task {_NONCE}", {**_TASK_OUTPUT, "run_nonce": "c" * 32}, "wrong_identity"),
        ("context session-1", {**_SESSION_OUTPUT, "observed_context_used_at_epoch": int(_NOW) - 301}, "stale_reading"),
        ("context session-1", {**_SESSION_OUTPUT, "observed_context_used_at_epoch": int(_NOW) + 61}, "invalid_output"),
        ("context session-1", {**_SESSION_OUTPUT, "observed_context_used_tokens": True}, "invalid_output"),
        ("context session-1", {**_SESSION_OUTPUT, "actual_context_window_tokens": 3000}, "unknown_reading"),
        ("context session-1", {**_SESSION_OUTPUT, "window_mismatch": True}, "unknown_reading"),
        ("context session-2", _SESSION_OUTPUT, "wrong_identity"),
        ("tracker_id C-0123", {"id": "C-0124"}, "wrong_identity"),
    ],
)
def test_unverified_claim_refuses_unusable_stale_or_unbound_values(monkeypatch, slot, output, reason) -> None:
    _reader(monkeypatch, output)
    result = cto_report.render(_template(slot))
    assert isinstance(result, cto_report.RefusedDraft)
    assert result.reason == reason


@pytest.mark.parametrize(
    ("template", "reason"),
    [
        ("plain prose", "missing_slots"),
        ("{{utc", "invalid_template"),
        ("utc}}", "invalid_template"),
        ("{{utc\n}}", "invalid_template"),
        ("{{ }}", "invalid_template"),
        ("{{nonesuch}}", "unknown_slot"),
        ("{{pr_state --repo 43}}", "invalid_selector"),
        ("{{utc $(date)}}", "invalid_selector"),
        ("{{task_id sample-task wrong-nonce}}", "invalid_selector"),
    ],
)
def test_unverified_template_cannot_supply_a_reader_command(monkeypatch, template, reason) -> None:
    calls = _reader(monkeypatch, None)
    result = cto_report.render(template)
    assert isinstance(result, cto_report.RefusedDraft)
    assert result.reason == reason
    assert calls == []


def test_repeated_slots_each_run_the_reader_and_keep_prose_literal(monkeypatch) -> None:
    outputs = iter([_PR_OUTPUT, {**_PR_OUTPUT, "state": "CLOSED"}])
    _configure(monkeypatch)

    def reader(command, **kwargs):
        assert command == _PR
        return subprocess.CompletedProcess(command, 0, json.dumps(next(outputs)), "")

    monkeypatch.setattr(cto_report.subprocess, "run", reader)
    result = cto_report.render("$(date) {{pr_state some/repo 43}} / {{pr_state some/repo 43}}")
    assert isinstance(result, cto_report.RenderedDraft)
    assert result.body == "$(date) MERGED / CLOSED"
    assert [reading.value for reading in result.evidence] == ["MERGED", "CLOSED"]


@pytest.mark.parametrize(
    ("exception", "reason"),
    [
        (FileNotFoundError(), "reader_failed"),
        (subprocess.TimeoutExpired(_PR, 15), "reader_timeout"),
    ],
)
def test_late_reader_failure_withholds_earlier_values_and_evidence_from_cli(
    monkeypatch, capsys, exception, reason
) -> None:
    _configure(monkeypatch)

    def reader(command, **kwargs):
        if command[0] == "date":
            return subprocess.CompletedProcess(command, 0, _TIMESTAMP + "\n", "")
        raise exception

    monkeypatch.setattr(cto_report.subprocess, "run", reader)
    monkeypatch.setattr(sys, "stdin", io.StringIO("Plain body {{utc}} says {{pr_state some/repo 43}}"))
    assert cto_report.main([]) == 3
    response = json.loads(capsys.readouterr().out)
    assert response == {"status": "refused", "slot": "pr_state", "reason": reason, "command": shlex.join(_PR)}


def test_context_expiring_during_another_read_refuses_whole_draft(monkeypatch) -> None:
    _configure(monkeypatch)
    current = _NOW
    monkeypatch.setattr(cto_report.time, "time", lambda: current)

    def reader(command, **kwargs):
        nonlocal current
        if command == _SESSION:
            output = {**_SESSION_OUTPUT, "observed_context_used_at_epoch": int(_NOW) - 299}
        else:
            current += 2
            output = _PR_OUTPUT
        return subprocess.CompletedProcess(command, 0, json.dumps(output), "")

    monkeypatch.setattr(cto_report.subprocess, "run", reader)
    result = cto_report.render("{{context session-1}} and {{pr_state some/repo 43}}")
    assert result == cto_report.RefusedDraft("stale_reading", "context session-1", shlex.join(_SESSION))


def test_codex_context_checks_rollout_session_and_latest_sample(monkeypatch, tmp_path) -> None:
    _configure(monkeypatch)
    rollout = tmp_path / "rollout.jsonl"

    def sample(timestamp, used):
        return {
            "type": "event_msg",
            "timestamp": timestamp,
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": used},
                    "model_context_window": 1000,
                },
            },
        }

    rollout.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"type": "session_meta", "payload": {"id": "session-1"}},
                sample("2026-12-14T05:00:00Z", 900),
                sample(_TIMESTAMP, 420),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    valid = cto_report.render("{{context session-1}}", codex_rollout=rollout)
    assert isinstance(valid, cto_report.RenderedDraft)
    assert valid.body == "42.0%"
    assert shlex.split(valid.evidence[0].command)[-1] == str(rollout)
    wrong = cto_report.render("{{context session-2}}", codex_rollout=rollout)
    assert isinstance(wrong, cto_report.RefusedDraft)
    assert wrong.reason == "wrong_identity"
    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sample(_TIMESTAMP, None)) + "\n")
    invalid = cto_report.render("{{context session-1}}", codex_rollout=rollout)
    assert isinstance(invalid, cto_report.RefusedDraft)
    assert invalid.reason == "missing_reading"


@pytest.mark.parametrize(
    ("status", "pace_reason", "expected"),
    [
        ("cool", "spend_down", "spending down credits"),
        ("near_cap", "credit_used_up", "credits used up"),
    ],
)
def test_pool_pace_renders_spend_down_and_credit_used_up_for_codex_a(
    monkeypatch, status: str, pace_reason: str, expected: str
) -> None:
    """Defect class (#3009): {{pool_pace codex:a}} refuses fresh spend_down or credit_used_up verdicts as unknown_reading."""
    output = {
        **_POOL_OUTPUT,
        "pools": {
            "codex:a": {
                "stale": False,
                "status": status,
                "pace_reason": pace_reason,
                "used_pct": 100.0 if status == "near_cap" else 42.0,
            },
        },
    }
    pool_cmd = ["curl", "--disable", "-fsS", "--proto", "=http,https", "--max-filesize", "4194304", "--", _POOL_URL]
    _reader(monkeypatch, output, expected=pool_cmd)
    result = cto_report.render("Codex a: {{pool_pace codex:a}}\n")
    assert result == cto_report.RenderedDraft(
        f"Codex a: {expected}\n",
        (cto_report.ReadingEvidence("pool_pace codex:a", expected, shlex.join(pool_cmd)),),
    )

    unmeasured = {
        **_POOL_OUTPUT,
        "pools": {"codex:a": {"stale": False, "status": "unknown", "pace_reason": "unmeasured", "used_pct": 42.0}},
    }
    _reader(monkeypatch, unmeasured, expected=pool_cmd)
    refused = cto_report.render("Codex a: {{pool_pace codex:a}}\n")
    assert refused == cto_report.RefusedDraft("unknown_reading", "pool_pace", shlex.join(pool_cmd))


def test_release_monitor_app_keeps_preexisting_app_and_monitor_roots_restores_it(tmp_path, tmp_path_factory) -> None:
    """Defect class (#3973): control-plane fixture teardown drops a Monitor app collected by another module."""
    import lu_machinery.api.main as api_main
    from lu_machinery.api.monitor_context import fixture_context
    from tests.control_plane.conftest import monitor_roots, release_monitor_app

    existing = SimpleNamespace(state=SimpleNamespace(ctx=fixture_context(tmp_path)))
    with pytest.MonkeyPatch.context() as outer, pytest.MonkeyPatch.context() as inner:
        outer.setitem(vars(api_main), "app", existing)
        gen = release_monitor_app.__wrapped__(inner)
        next(gen)
        with pytest.raises(StopIteration):
            next(gen)
        assert vars(api_main).get("app") is existing

        roots = monitor_roots.__wrapped__(tmp_path_factory)
        try:
            next(roots)
            assert "app" not in vars(api_main)
        finally:
            with pytest.raises(StopIteration):
                next(roots)
        assert vars(api_main).get("app") is existing


def test_release_monitor_app_drains_jobs_of_discarded_app(tmp_path) -> None:
    """Defect class (#3973): dropping a test-built Monitor app without draining leaves detached orient jobs orphaned."""
    import lu_machinery.api.main as api_main
    from lu_machinery.api.monitor_context import fixture_context
    from tests.control_plane.conftest import release_monitor_app

    ctx = fixture_context(tmp_path)
    with pytest.MonkeyPatch.context() as outer, pytest.MonkeyPatch.context() as inner:
        outer.delitem(vars(api_main), "app", raising=False)
        try:
            gen = release_monitor_app.__wrapped__(inner)
            next(gen)
            vars(api_main)["app"] = SimpleNamespace(state=SimpleNamespace(ctx=ctx))
            started = threading.Event()
            worker = api_main._schedule_detached_orient_refresh(
                "probe", lambda: (started.set(), {"ok": True})[1], api_main._orient_state(ctx), collect_slot=False
            )
            assert started.wait(5)
            with pytest.raises(StopIteration):
                next(gen)
            state = api_main._orient_state(ctx)
            assert "app" not in vars(api_main) and not worker.is_alive() and not state.refresh_threads and not state.values
        finally:
            api_main.reset_detached_orient_state_for_tests(ctx)
