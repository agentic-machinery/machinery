"""Claude Code fallback wrapper for wiki compilation."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from .agent_runtime_call import call_agent_with_fallback
from .fallback import CallResult


def call_claude_with_fallback(
    prompt: str,
    *,
    task_name: str,
    preferred_model: str | None = None,
    effort: str | None = None,
    per_rung_timeout_s: int | None = None,
    overall_timeout_s: int | None = None,
    max_retries: int = 3,
    cwd: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    logger: Callable[[str], None] | None = None,
    sleep_fn: Callable[[int, str], None] | None = None,
) -> CallResult:
    """Call Claude Code through the agent_runtime adapter. Omitted effort uses ``ai_llm.claude_effort``."""
    from lu_machinery.config_layer.agent_defaults import ai_llm_claude_effort, claude_model_ladder

    ladder = claude_model_ladder()
    return call_agent_with_fallback(
        agent_name="claude",
        prompt=prompt,
        task_name=task_name,
        preferred_model=preferred_model if preferred_model is not None else ladder[0],
        fallback_models=ladder,
        effort=effort if effort is not None else ai_llm_claude_effort(),
        per_rung_timeout_s=per_rung_timeout_s,
        overall_timeout_s=overall_timeout_s,
        max_retries=max_retries,
        cwd=cwd,
        base_env=base_env,
        logger=logger,
        sleep_fn=sleep_fn,
    )
