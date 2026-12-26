"""Codex fallback wrapper for wiki compilation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from .agent_runtime_call import call_agent_with_fallback
from .fallback import CallResult


def _current_sol() -> str:
    """The model catalog's current Sol (the openai_frontier seat holder)."""
    from lu_machinery.review.model_catalog import load_model_catalog

    return str(load_model_catalog()["seats"]["openai_frontier"]["model_id"])


def call_codex_with_fallback(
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
    """Call Codex through the agent_runtime adapter. Omitted effort uses the configured Codex default."""
    from lu_machinery.config_layer.agent_defaults import agent_default_effort

    sol = _current_sol()
    preferred_model = sol if preferred_model is None else preferred_model
    if preferred_model != sol:
        raise ValueError(f"Codex model {preferred_model!r} rejected; only {sol} is approved")
    return call_agent_with_fallback(
        agent_name="codex",
        prompt=prompt,
        task_name=task_name,
        preferred_model=preferred_model,
        fallback_models=(sol,),
        effort=effort if effort is not None else agent_default_effort("codex"),
        per_rung_timeout_s=per_rung_timeout_s,
        overall_timeout_s=overall_timeout_s,
        max_retries=max_retries,
        cwd=cwd,
        base_env=base_env,
        logger=logger,
        sleep_fn=sleep_fn,
    )
