"""An ordinary ask to a seat that ACP cannot start without tools runs as a read-only dispatch (#3410)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.ai_agent_bridge import _acp_compat, _cli
from lu_machinery.ai_agent_bridge import _dispatch_wrappers as wrappers
from lu_machinery.dispatcher.cli import build_parser
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots", "bridge_wake_dir", "acp_runs_in_product")

DISPATCH_SEATS = {"codex": "gpt-6.2-sol", "agy": "gemini-4-neon-high"}


@pytest.fixture
def dispatcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """A dispatcher that records its starts, refuses a used id and answers; ACP must stay untouched.

    Like the real one, its record names the answer file from the start, whether or not the run wrote it.
    """
    seen = SimpleNamespace(starts=[], prompts=[], waits=[], refusal=None, status="done", code=0, answer="four\n")
    answer = tmp_path / "answer.md"

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        verb = command[4]
        if verb == "wait":
            seen.waits.append(command[5])
            if seen.answer is not None:
                answer.write_text(seen.answer, encoding="utf-8")
            state = {"status": seen.status, "result_file": str(answer)}
            return subprocess.CompletedProcess(command, seen.code, stdout=json.dumps(state))
        assert verb == "dispatch"
        args = build_parser().parse_args(command[4:])
        if seen.refusal:
            return subprocess.CompletedProcess(command, 2, stdout="", stderr=seen.refusal)
        if args.task_id in [start.task_id for start in seen.starts]:
            refusal = "dispatcher: task id already exists; choose a new task id"
            return subprocess.CompletedProcess(command, 2, stdout="", stderr=refusal)
        seen.starts.append(args)
        seen.prompts.append(Path(args.prompt_file).read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(wrappers.github_client, "run", run)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "fleet-comms"))
    monkeypatch.setattr(
        "lu_machinery.ai_agent_bridge._job_host_forward.maybe_forward_compat_ask", lambda *_a, **_k: None
    )
    return seen


def _no_acp_job(*_args: object, **_kwargs: object) -> None:
    pytest.fail("the question went to ACP")


def _ask(monkeypatch: pytest.MonkeyPatch, seat: str, question: str = "What is 2+2?", *options: str) -> None:
    argv = ["ab", f"ask-{seat}", question, "--task-id", "sum", "--from", "claude", *options]
    monkeypatch.setattr(sys, "argv", argv)
    _cli.main()


@pytest.mark.parametrize("seat", DISPATCH_SEATS)
def test_ask_command_answers_through_a_read_only_dispatch_and_says_so(
    seat: str, dispatcher: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the command would lose its answer, write, or start the seat over ACP."""
    monkeypatch.setattr(_acp_compat, "_run_single_acp_job", _no_acp_job)
    attachment = tmp_path / "facts.txt"
    attachment.write_text("use base ten", encoding="utf-8")

    _ask(monkeypatch, seat, "What is 2+2?", "--data", str(attachment))

    (start,) = dispatcher.starts
    assert (start.agent, start.model, start.mode) == (seat, DISPATCH_SEATS[seat], "read-only")
    assert start.worktree is not None and start.no_queue and not start.require_review_verdict
    assert dispatcher.prompts == ["What is 2+2?\n\n--- attached inert text ---\nuse base ten"]
    out, err = capsys.readouterr()
    assert out.strip() == "four"
    notices = [line for line in err.splitlines() if "cannot start without tools" in line]
    assert notices == [
        f"{seat} cannot start without tools over ACP: the question runs as the read-only dispatch {start.task_id}."
    ]
    assert f"deprecated ask-{seat}: read-only dispatch; outcome=replied" in err


def test_same_question_joins_its_first_run_and_another_question_starts_its_own(
    dispatcher: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a repeated ask pays twice, is refused, or gets the answer of another question."""
    for question in ("What is 2+2?", "What is 2+2?", "What is 3+1?"):
        _ask(monkeypatch, "codex", question)
        assert capsys.readouterr().out.strip() == "four"

    first, other = (start.task_id for start in dispatcher.starts)
    assert first != other
    assert dispatcher.waits == [first, first, other]


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        ({"refusal": "dispatcher: host is full"}, "ended as not_started: .*host is full"),
        ({"status": "failed", "code": 1, "answer": None}, "ended as failed"),
        ({"status": "failed", "code": 1, "answer": "half an ans"}, "ended as failed"),
        ({"status": "running", "code": 124, "answer": None}, "ended as running: it still runs"),
        ({"answer": None}, "ended as no_answer: its answer cannot be read"),
        ({"answer": " \n"}, "ended as no_answer"),
    ],
    ids=["not-started", "failed", "failed-with-partial-text", "still-running", "answer-file-missing", "answer-empty"],
)
def test_ask_without_an_answer_exits_with_the_reason_and_prints_nothing(
    run: dict[str, object], reason: str, dispatcher: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a dispatch without a complete answer looks answered, crashes, or its partial text is printed."""
    vars(dispatcher).update(run)
    with pytest.raises(SystemExit, match=reason):
        _ask(monkeypatch, "codex")
    assert capsys.readouterr().out == ""


def test_ask_cursor_is_refused_with_the_commands_that_work(
    dispatcher: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the question starts a closed model, or the asker is not told where to ask."""
    monkeypatch.setattr(_acp_compat, "_run_single_acp_job", _no_acp_job)
    with pytest.raises(SystemExit) as refusal:
        _ask(monkeypatch, "cursor")
    message = str(refusal.value)
    assert "Grok is closed" in message and "ask-codex" in message and "ask-agy" in message
    assert "\n" not in message
    assert dispatcher.starts == []


def test_seat_that_starts_without_tools_stays_on_acp_and_its_quota_substitute_is_dispatched(
    dispatcher: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when ask-claude leaves ACP, or its substitute codex is started there with tools."""
    asked: list[str] = []

    def over_quota(seat: SimpleNamespace, *_args: object, **_kwargs: object) -> tuple[object, None, dict[str, object]]:
        asked.append(seat.recipient)
        return SimpleNamespace(ok=False, response=""), None, {"substitute": True, "reason": "rate_limited"}

    monkeypatch.setattr(_acp_compat, "_run_single_acp_job", over_quota)
    _ask(monkeypatch, "claude")

    assert asked == ["claude"]
    assert [start.agent for start in dispatcher.starts] == ["codex"]
    out, err = capsys.readouterr()
    assert out.strip() == "four"
    assert "ACP substitution: claude -> codex (reason: rate_limited)" in err
