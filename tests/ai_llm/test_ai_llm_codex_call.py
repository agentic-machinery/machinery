from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest


from lu_machinery.agent_runtime.result import Result
from lu_machinery.ai_llm.codex_call import call_codex_with_fallback
from tests.helpers import current_sol

CURRENT_SOL = current_sol()


def _result(
    *,
    ok: bool,
    response: str = "",
    stderr_excerpt: str | None = None,
    model: str = CURRENT_SOL,
) -> Result:
    return Result(
        ok=ok,
        agent="codex",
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


@pytest.mark.parametrize("max_retries", [1, 2])
def test_retry_exhaustion_never_falls_back_to_gpt5(tmp_path, max_retries):
    with patch(
        "lu_machinery.ai_llm.agent_runtime_call.runner.invoke", return_value=_result(ok=False, stderr_excerpt="broken")
    ) as invoke:
        result = call_codex_with_fallback(
            "prompt", task_name="test", cwd=tmp_path, max_retries=max_retries,
            logger=lambda _: None, sleep_fn=lambda *_: None,
        )
    assert result.response_text is None
    assert result.error_message == "broken"
    assert invoke.call_count == max_retries
    assert {call.kwargs["model"] for call in invoke.call_args_list} == {CURRENT_SOL}
    assert {call.kwargs["effort"] for call in invoke.call_args_list} == {"high"}


def test_unapproved_preference_never_calls_runner(tmp_path):
    with patch("lu_machinery.ai_llm.agent_runtime_call.runner.invoke") as invoke:
        with pytest.raises(ValueError, match="rejected"):
            call_codex_with_fallback("prompt", task_name="test", preferred_model="gpt-5.5", cwd=tmp_path)
    invoke.assert_not_called()
