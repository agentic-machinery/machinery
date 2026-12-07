from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest


from lu_machinery.agent_runtime.result import Result
from lu_machinery.ai_llm.claude_call import call_claude_with_fallback
from lu_machinery.ai_llm.codex_call import call_codex_with_fallback
from tests.helpers import current_sol

WRAPPERS = pytest.mark.parametrize(
    ("call", "identity"),
    [
        (call_claude_with_fallback, {"agent": "claude", "model": "claude-opus-4-7"}),
        (call_codex_with_fallback, {"agent": "codex", "model": current_sol()}),
    ],
    ids=["claude", "codex"],
)


def _result(
    *,
    ok: bool,
    response: str = "",
    stderr_excerpt: str | None = None,
    agent: str = "claude",
    model: str = "claude-opus-4-7",
) -> Result:
    return Result(
        ok=ok,
        agent=agent,
        model=model,
        mode="read-only",
        response=response,
        stderr_excerpt=stderr_excerpt,
        duration_s=1.0,
        session_id=None,
        rate_limited=False,
        stalled=False,
        returncode=0 if ok else 1,
    )


@WRAPPERS
def test_happy_path_returns_callresult(tmp_path, call, identity):
    with patch(
        "lu_machinery.ai_llm.agent_runtime_call.runner.invoke",
        return_value=_result(ok=True, response="done", **identity),
    ) as invoke:
        result = call(
            "prompt",
            task_name="unit-test",
            cwd=tmp_path,
            logger=lambda _msg: None,
            sleep_fn=lambda _seconds, _reason: None,
        )

    assert result.response_text == "done"
    assert result.error_message is None
    invoke.assert_called_once()
    if call is call_claude_with_fallback:
        assert invoke.call_args.kwargs["tool_config"] is None


def test_returns_error_on_runner_failure(tmp_path):
    with patch(
        "lu_machinery.ai_llm.agent_runtime_call.runner.invoke",
        return_value=_result(ok=False, stderr_excerpt="broken"),
    ):
        result = call_claude_with_fallback(
            "prompt",
            task_name="unit-test",
            cwd=tmp_path,
            max_retries=1,
            logger=lambda _msg: None,
            sleep_fn=lambda _seconds, _reason: None,
        )

    assert result.response_text is None
    assert result.error_message == "broken"


@WRAPPERS
def test_respects_max_retries(tmp_path, call, identity):
    responses = [
        _result(ok=False, stderr_excerpt="first", **identity),
        _result(ok=False, stderr_excerpt="second", **identity),
        _result(ok=True, response="done", **identity),
    ]

    with patch("lu_machinery.ai_llm.agent_runtime_call.runner.invoke", side_effect=responses):
        result = call(
            "prompt",
            task_name="unit-test",
            cwd=tmp_path,
            max_retries=3,
            logger=lambda _msg: None,
            sleep_fn=lambda _seconds, _reason: None,
        )

    assert result.response_text == "done"
    assert [attempt.status for attempt in result.attempts] == [
        "retryable_error",
        "retryable_error",
        "success",
    ]
