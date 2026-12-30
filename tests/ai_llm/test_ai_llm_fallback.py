from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest


from lu_machinery.ai_llm.fallback import (
    AGY_GEMINI_MODEL,
    PRIMARY_GEMINI_MODEL,
    AttemptOutcome,
    build_gemini_ladder,
    call_gemini_with_fallback,
    run_gemini_fallback_ladder,
)


RETIRED_FLASH_MODELS = ("gemini-3.8-flash-high", "gemini-3.8-flash-low")


@pytest.fixture(autouse=True)
def isolate_gemini_auth_state(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_AUTH_MODE", "auto")
    monkeypatch.setenv(
        "LU_GEMINI_COOLDOWN_PATH",
        str(tmp_path / "gemini-cooldown.json"),
    )


@pytest.mark.parametrize("auth_modes", [("api", "oauth"), ("oauth",)], ids=["api-oauth", "oauth-only"])
def test_build_gemini_ladder_keeps_hydrogen_on_agy_only(auth_modes):
    ladder = build_gemini_ladder(allowed_auth_modes=auth_modes)

    assert [(r.cli, r.model, r.auth_mode) for r in ladder] == [
        ("agy-cli", AGY_GEMINI_MODEL, None),
    ]
    assert [r.index for r in ladder] == [1]
    assert all(r.total == 1 for r in ladder)


@pytest.mark.parametrize("model", [PRIMARY_GEMINI_MODEL, *RETIRED_FLASH_MODELS, "custom-model"])
@pytest.mark.parametrize("auth_modes", [("api", "oauth"), ("api",), ("oauth",)])
def test_gemini_ladder_separates_agy_and_gemini_cli_and_refuses_retired_models(model, auth_modes):
    if model in RETIRED_FLASH_MODELS:
        with pytest.raises(ValueError, match="is retired in the model catalog"):
            build_gemini_ladder(model, allowed_auth_modes=auth_modes)
        return

    ladder = build_gemini_ladder(model, allowed_auth_modes=auth_modes)
    if model == PRIMARY_GEMINI_MODEL:
        expected = [] if auth_modes == ("api",) else [("agy-cli", model, None)]
    else:
        expected = [("gemini-cli", model, mode) for mode in auth_modes]
    assert [(r.cli, r.model, r.auth_mode) for r in ladder] == expected


@pytest.mark.parametrize("model", [
    PRIMARY_GEMINI_MODEL, AGY_GEMINI_MODEL, *RETIRED_FLASH_MODELS,
    "gemini-3.7-flash-high", "uncatalogued-model",
])
def test_frozen_gemini_cli_is_terminal_before_any_provider_call(model, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("a refused route must not call a provider or fallback")

    with patch("subprocess.Popen", forbidden), patch(
        "lu_machinery.ai_llm.fallback._run_agy_via_runtime", forbidden,
    ):
        result = call_gemini_with_fallback(
            "prompt", task_name="refusal", preferred_model=model,
            cwd=tmp_path, agy_runner=forbidden, sleep_fn=forbidden,
        )

    assert not result.ok
    assert result.error_message
    assert result.response_text is None
    assert result.model_used is None
    assert result.cli_used is None
    assert result.attempts == []
    assert result.elapsed_s == 0.0
    assert list(tmp_path.iterdir()) == []


def test_agy_retryable_error_exhausts_ladder_without_flash_cli():
    outcomes = {
        (AGY_GEMINI_MODEL, None): AttemptOutcome(
            status="retryable_error",
            elapsed_s=0.1,
            stderr_excerpt="agy unavailable",
        ),
    }
    seen: list[tuple[str, str | None]] = []

    def runner(rung, _attempt_idx, _timeout_s):
        key = (rung.model, rung.auth_mode)
        seen.append(key)
        return outcomes[key]

    result = run_gemini_fallback_ladder(
        task_name="agy-fallback-test",
        attempt_runner=runner,
        allowed_auth_modes=("api", "oauth"),
        logger=lambda _msg: None,
        sleep_fn=lambda _seconds, _reason: None,
    )

    assert result.ok is False
    assert result.model_used is None
    assert result.cli_used is None
    assert "all 1 Gemini fallback rungs exhausted" in result.error_message
    assert seen == [
        (AGY_GEMINI_MODEL, None),
    ]
