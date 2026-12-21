"""Product PR 12940 Stop-hook regression, ported without changing its four cases."""

import contextlib
import json
import os
from pathlib import Path

import pytest

from lu_machinery import driver_state
from lu_machinery.ai_agent_bridge.monitor_client import MonitorClient
from lu_machinery.fleet_comms import seat_wait
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.session_canary import claude_lane

SYNTHETIC_WORKER_TARGET = 7


@pytest.fixture
def state(tmp_path, monkeypatch):
    path = tmp_path / ".claude" / "infra-epic" / "DRIVER-STATE.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "# Driver state: infra\n\n## Epic\n- Stream: infra\n\n"
        "## Current goals\n1. fix X — DONE WHEN: CI green\n\n## Next step\n- open PR\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(driver_state.STATE_ENV, str(path))
    monkeypatch.setenv("SESSION_EPIC", "infra")
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "gemini-infra")
    monkeypatch.delenv(driver_state.MIN_WORKERS_ENV, raising=False)
    return path



def _workers(root, seat, n, status="running"):
    tasks = root / "batch_state" / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (tasks / f"t{i}.json").write_text(
            json.dumps({"task_id": f"t{i}", "run_nonce": f"nonce-{i}", "initiator": seat, "status": status}),
            encoding="utf-8",
        )
    (tasks / "other.json").write_text(json.dumps({"initiator": "codex-devops", "status": "running"}), encoding="utf-8")



@pytest.fixture(autouse=True)
def live_monitor(monkeypatch):
    """Replace only the live Monitor transport; never contact another lane."""

    def get(_client, path, **_kwargs):
        task_id = path.split("/")[-1].split("?")[0]
        record = driver_state.tasks_dir() / f"{task_id}.json"
        if not record.is_file():
            return 404, "", {}
        task = json.loads(record.read_text(encoding="utf-8"))
        return 200, json.dumps({"task": task, "alive": True}), {}

    monkeypatch.setattr(MonitorClient, "get", get)



@pytest.fixture
def driver(state, tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "gemini-infra")
    monkeypatch.setenv(driver_state.MIN_WORKERS_ENV, str(SYNTHETIC_WORKER_TARGET))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "batch_state" / "tasks"))
    return tmp_path



_HUMAN_PROMPT = {"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed"}



_NOTIFICATION_PROMPT = {
    "type": "user",
    "origin": {"kind": "task-notification", "producer": "session-task"},
    "turnOrigin": "task_notification",
    "promptSource": "system",
}



_TOOL_RESULT = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}



_STOP_FEEDBACK = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "Stop hook feedback: ..."}}



@pytest.mark.parametrize(
    ("turn", "blocked"),
    [
        pytest.param([_HUMAN_PROMPT, _TOOL_RESULT, _STOP_FEEDBACK], False, id="operator-turn-allows-question"),
        pytest.param([_HUMAN_PROMPT, _NOTIFICATION_PROMPT, _TOOL_RESULT], True, id="notification-turn-blocks"),
        pytest.param(None, True, id="unreadable-transcript-blocks"),
        pytest.param([_HUMAN_PROMPT, "not json"], True, id="undecodable-row-blocks"),
    ],
)
def test_claude_stop_hook_blocks_operator_conversation_or_goes_silent_on_autonomous_turns(
    driver, monkeypatch, turn, blocked
):
    """Defect class: the Stop hook nags the operator's own turn, or falls silent on an autonomous one."""
    _workers(driver, "gemini-infra", SYNTHETIC_WORKER_TARGET)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(driver))
    transcript = driver / "claude-transcript.jsonl"
    if turn is not None:
        rows = [{**row, "message": {"role": "user", "content": "go"}} if "origin" in row else row for row in turn]
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "?"}]}})
        transcript.write_text(
            "".join(f"{r if isinstance(r, str) else json.dumps(r)}\n" for r in rows), encoding="utf-8"
        )
    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "cwd": str(driver),
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": "Option A or option B for #10117. Which should I take?",
    }
    out = driver_state.cmd_claude_stop_hook(json.dumps(payload))
    if blocked:
        assert out["decision"] == "block"
        assert "ends on a question" in out["reason"]
    else:
        assert out == {}


def test_stale_recall_marker_cannot_suppress_driver_pointer_or_stop_policy(driver, monkeypatch):
    """The compact hook owns recovery. Later events must ignore obsolete private state."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(driver))
    monkeypatch.setenv("SESSION_STREAM_HARNESS", "claude-code")
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv("LU_STATE_ROOT", str(driver))
    marker = driver / ".agent/sessions/test.recall"
    marker.parent.mkdir(parents=True)
    marker.write_text("stale")
    event = {"session_id": "test", "hook_event_name": "SessionStart", "source": "compact"}
    assert driver_state.cmd_claude_hook(json.dumps(event)) == {}
    event.update(source="resume")
    context = driver_state.cmd_claude_hook(json.dumps(event))["hookSpecificOutput"]["additionalContext"]
    assert "render --lane infra" in context and "handoff_note" in context and "recall" not in context
    event.update(hook_event_name="UserPromptSubmit")
    assert driver_state.cmd_claude_hook(json.dumps(event))["hookSpecificOutput"]["additionalContext"] == context
    event.update(hook_event_name="Stop", last_assistant_message="Should I restart?")
    assert driver_state.cmd_claude_stop_hook(json.dumps(event))["decision"] == "block"
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker")
    assert driver_state.cmd_claude_stop_hook(json.dumps(event)) == {}
    event.update(hook_event_name="UserPromptSubmit")
    assert driver_state.cmd_claude_hook(json.dumps(event)) == {}


@pytest.fixture
def claude_cto(tmp_path, monkeypatch):
    """The launcher's Claude CTO session over an isolated Fleet store, with no worker target."""
    path = tmp_path / ".claude" / "epics-epic" / "DRIVER-STATE.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Driver state: epics\n\n## Epic\n- Stream: epics\n", encoding="utf-8")
    plane = tmp_path / "plane"
    with AuthorityService(root=plane):
        pass
    for name, value in {
        driver_state.STATE_ENV: str(path),
        "SESSION_EPIC": "epics",
        "SESSION_SEAT": "cto",
        "SESSION_HANDOFF_AGENT": "claude-epics",
        "SESSION_STREAM_HARNESS": "claude-code",
        "CLAUDE_PROJECT_DIR": str(tmp_path),
        "FLEET_COMMS_ROOT": str(plane),
    }.items():
        monkeypatch.setenv(name, value)
    # A dispatched worker's own environment must not turn the seat under test into a non-seat.
    for name in (driver_state.MIN_WORKERS_ENV, *claude_lane._EXCLUDED):
        monkeypatch.delenv(name, raising=False)
    return plane


def _stop(text="All workers are running; the armed wait will wake me.", **fields):
    payload = {"session_id": "s1", "hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": text}
    return driver_state.cmd_claude_stop_hook(json.dumps({**payload, **fields}))


_WAKE_COMMAND = (
    'LU_INBOX_WORKER=claude-cto-s1 "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms seat-wait '
    "--recipient claude-cto --watch-cto-tasks --timeout 2700"
)


@pytest.mark.parametrize(
    ("armed_for", "text", "refusal"),
    [
        pytest.param(None, None, "no inbox wake is armed for this session", id="no-wait-refused"),
        pytest.param("claude-cto-s1", None, None, id="own-wait-allowed"),
        pytest.param("claude-cto-s0", None, "no inbox wake is armed for this session", id="predecessor-wait-refused"),
        pytest.param(None, "CTO-ESCALATION: may I delete the old corpus?", "no inbox wake is armed", id="escalation-refused"),
        pytest.param("claude-cto-s1", "CTO-ESCALATION: may I delete the old corpus?", None, id="escalation-with-wait"),
        pytest.param(None, "CTO-HANDOVER: note written and restart requested.", None, id="handover-allowed"),
        pytest.param(None, "Done. CTO-HANDOVER: not the start of the message.", "no inbox wake is armed", id="marker-must-lead"),
    ],
)
def test_claude_cto_cannot_end_a_turn_without_an_armed_inbox_wake_of_its_own_session(
    claude_cto, armed_for, text, refusal
):
    """Defect class: the Claude CTO seat ends a turn with no inbox wake armed, so worker mail waits unread
    until the owner types (#3091); or the gate counts a wait that cannot wake this session."""
    with contextlib.ExitStack() as waits:
        if armed_for:
            waits.enter_context(seat_wait._armed_wait(claude_cto, "claude-cto", armed_for))
        out = _stop(text) if text else _stop()
    if refusal is None:
        assert out == {}
        return
    assert out["decision"] == "block"
    assert refusal in out["reason"] and _WAKE_COMMAND in out["reason"]
    # An escalation is not a question to answer: only the missing wake is named.
    assert "ends on a question" not in out["reason"]


@pytest.mark.parametrize("fault", ["unknown-store", "no-session-identity"])
def test_claude_cto_stop_refuses_unknown_wake_state_and_the_retry_budget_bounds_it(
    claude_cto, monkeypatch, fault
):
    """Defect class: unknown wake state passes as armed, or a wake that cannot be armed re-enters
    Stop forever (#2191)."""
    fields = {}
    if fault == "unknown-store":
        (claude_cto / "seat_wait_state").write_text("", encoding="utf-8")
        expected = "the inbox wake state is unknown"
    else:
        fields["session_id"] = "../s1"
        expected = "this session's identity is missing"
    answers = [_stop(**fields) for _ in range(driver_state.MAX_CONSECUTIVE_CONTINUES + 1)]
    assert [a.get("decision") for a in answers[:-1]] == ["block"] * driver_state.MAX_CONSECUTIVE_CONTINUES
    assert all(expected in a["reason"] for a in answers[:-1])
    assert "decision" not in answers[-1] and answers[-1]["systemMessage"].startswith("DRIVER-GATE-FAILED")
    # The budget is per run of refusals: the next turn is gated again.
    assert _stop(**fields)["decision"] == "block"


@pytest.mark.parametrize("armed", [False, True], ids=["no-wait-refused", "own-wait-allowed"])
def test_claude_cto_wake_gate_survives_a_failed_driver_state_seed(claude_cto, monkeypatch, tmp_path, armed):
    """Defect class: the launcher's best-effort pointer seed fails and the missing file silently
    disables the wake gate, so the CTO seat ends its turn with nothing armed."""
    pointer = Path(os.environ[driver_state.STATE_ENV])
    pointer.unlink()
    pointer.parent.rmdir()
    # With no pointer only the wake is judged: a worker target or a closing question must not block.
    monkeypatch.setenv(driver_state.MIN_WORKERS_ENV, "1")
    with contextlib.ExitStack() as waits:
        if armed:
            waits.enter_context(seat_wait._armed_wait(claude_cto, "claude-cto", "claude-cto-s1"))
        out = _stop("Should I restart?")
    if armed:
        assert out == {}
    else:
        assert out["decision"] == "block"
        assert "no inbox wake is armed for this session" in out["reason"] and _WAKE_COMMAND in out["reason"]
        assert "ends on a question" not in out["reason"] and "worker" not in out["reason"]
    assert not pointer.exists()
    # Another checkout that inherits the launcher environment is still not the CTO session.
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "elsewhere"))
    assert _stop() == {}


@pytest.mark.parametrize("pointer", ["seeded", "missing"])
def test_claude_cto_wake_gate_refuses_once_per_turn_when_the_retry_counter_cannot_be_stored(claude_cto, pointer):
    """Defect class: the write fault that lost the pointer also denies the retry counter, and the
    counter failure lets the first Stop end the turn with no wake armed; or, with nothing to count
    refusals, the gate re-enters Stop forever (#2191)."""
    state = Path(os.environ[driver_state.STATE_ENV])
    if pointer == "missing":
        state.unlink()
    (state.parent / "stop-counters").write_text("not a directory", encoding="utf-8")
    first = _stop()
    assert first["decision"] == "block"
    assert "no inbox wake is armed for this session" in first["reason"] and _WAKE_COMMAND in first["reason"]
    # Claude Code reports the continuation a Stop refusal started; that one may end, visibly.
    again = _stop(stop_hook_active=True)
    assert "decision" not in again and again["systemMessage"].startswith("DRIVER-GATE-FAILED")
    assert "no inbox wake is armed for this session" in again["systemMessage"]
    # A payload without the flag cannot be bounded, so it is not refused either.
    payload = {"session_id": "s1", "hook_event_name": "Stop", "last_assistant_message": "Done."}
    assert "decision" not in driver_state.cmd_claude_stop_hook(json.dumps(payload))
    assert _stop()["decision"] == "block"  # the next turn is gated again
    with seat_wait._armed_wait(claude_cto, "claude-cto", "claude-cto-s1"):
        assert _stop() == {}


@pytest.mark.parametrize("seat", ["claude-lane", "codex-cto-environment"])
@pytest.mark.parametrize("pointer", ["seeded", "missing"])
def test_inbox_wake_gate_is_only_for_the_claude_cto_seat(claude_cto, monkeypatch, seat, pointer):
    """Defect class: the gate leaks onto a seat with no seat-wait protocol and blocks every stop there."""
    if seat == "claude-lane":
        monkeypatch.delenv("SESSION_SEAT")
    else:
        monkeypatch.setenv("SESSION_STREAM_HARNESS", "codex-cli")
    if pointer == "missing":
        Path(os.environ[driver_state.STATE_ENV]).unlink()
    assert _stop() == {}
