"""Tests for live runtime overrides of models, review ladders, routing, and default accounts (agentic-machinery/machinery#2358).

Each test names the defect class it catches (docs/best-practices/test-quality.md).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lu_machinery.agent_runtime import (
    agy_accounts,
    attempt_boundary,
    codex_accounts,
    failover,
    registry,
    target_admission,
)
from lu_machinery.agent_runtime.adapters.agy import AgyAdapter
from lu_machinery.agent_runtime.adapters.claude import ClaudeAdapter
from lu_machinery.agent_runtime.adapters.deepseek import DeepSeekAdapter
from lu_machinery.agent_runtime.adapters.grok_build import GrokBuildAdapter
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError
from lu_machinery.config_layer import cli as config_cli
from lu_machinery.dispatcher import admission, checks
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.dispatcher.providers import agy as agy_provider
from lu_machinery.dispatcher.providers import claude as claude_provider
from lu_machinery.dispatcher.providers import opencode as opencode_provider
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.fleet import routing_policy
from lu_machinery.fleet.claude_account_lane import ClaudeAccount
from lu_machinery.review import ukrainian_seats
from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES, ResolverInputs, resolve_reviewer


def _make_override_dir(tmp_path: Path, name: str = "overrides") -> Path:
    d = tmp_path / name
    d.mkdir(mode=0o755)
    return d


def _write_override(directory: Path, name: str, content: str, mode: int = 0o644) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def test_model_catalog_override_updates_resolve_reviewer_and_restores_on_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: reviewer_resolver freezes model_catalog.yaml at import time or ignores override removal."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    # Packaged default: google_bounded (gemini-4-neon-high) is paused for code/infra review ([ukrainian]).
    assert "code" not in REVIEW_CANDIDATES["gemini-4-neon-high"].review_profiles

    # Override: disable codex and grok endpoints and re-enable gemini-4-neon-high for code review.
    override_path = _write_override(
        override_dir,
        "model_catalog.yaml",
        (
            "review_scheduler:\n"
            "  endpoints:\n"
            "    codex:\n"
            "      formal_review_eligible: false\n"
            "    grok:\n"
            "      formal_review_eligible: false\n"
            "seats:\n"
            "  google_bounded:\n"
            "    routes:\n"
            "      native:\n"
            "        review_profiles: [code, infra, ukrainian]\n"
        ),
    )

    assert "code" in REVIEW_CANDIDATES["gemini-4-neon-high"].review_profiles
    assert REVIEW_CANDIDATES["openai_frontier"].formal_review_eligible is False

    res = resolve_reviewer(
        ResolverInputs(
            author_model="claude-opus-5-5",
            review_profile="code",
            risk="high",
            structural=True,
            claude_account=ClaudeAccount("a", "builtin"),
        ),
        recent_review_counts={},
    )
    assert res.selected is not None
    assert res.selected.name == "gemini-4-neon-high"
    assert res.selected.concrete_model == "gemini-4-neon"

    # Removing the override restores the packaged defaults live with no restart.
    override_path.unlink()
    assert "code" not in REVIEW_CANDIDATES["gemini-4-neon-high"].review_profiles
    assert REVIEW_CANDIDATES["openai_frontier"].formal_review_eligible is True
    restored = resolve_reviewer(
        ResolverInputs(
            author_model="claude-opus-5-5",
            review_profile="code",
            risk="high",
            structural=True,
            claude_account=ClaudeAccount("a", "builtin"),
        ),
        recent_review_counts={},
    )
    assert restored.selected is not None
    assert restored.selected.name != "gemini-4-neon-high"


def test_model_catalog_override_updates_agy_wire_model_and_model_families(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: agy.transport_model or checks._model_families reads packaged YAML directly and ignores overrides."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    assert agy_provider.transport_model("claude-sonnet-5-5") == "claude-sonnet-5-5-high"

    override_path = _write_override(
        override_dir,
        "model_catalog.yaml",
        (
            "models:\n"
            "  claude-sonnet-5-5:\n"
            "    routing_wire_ids:\n"
            "      agy: claude-sonnet-5-5-medium\n"
        ),
    )

    assert agy_provider.transport_model("claude-sonnet-5-5") == "claude-sonnet-5-5-medium"
    assert checks._model_families()["claude-sonnet-5-5-medium"] == "anthropic"

    override_path.unlink()
    assert agy_provider.transport_model("claude-sonnet-5-5") == "claude-sonnet-5-5-high"


def test_agent_defaults_override_updates_claude_codex_agy_default_accounts_and_restores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: admission.default_account or account resolvers ignore runtime agent_defaults.yaml overrides."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    assert admission.default_account("claude") == ("a", "builtin")
    assert admission.default_account("codex") == ("sub", "builtin")
    assert admission.default_account("agy") == ("a", "builtin")

    override_path = _write_override(
        override_dir,
        "agent_defaults.yaml",
        (
            "accounts:\n"
            "  claude:\n"
            "    default: b\n"
            "  codex:\n"
            "    default: b-sub\n"
            "  agy:\n"
            "    default: b\n"
        ),
    )

    assert admission.default_account("claude") == ("b", "config-override")
    assert admission.default_account("codex") == ("b-sub", "config-override")
    assert admission.default_account("agy") == ("b", "config-override")
    assert attempt_boundary.resolve_dispatch_claude_account(None) == ("b", "config-override")
    assert codex_accounts.resolve_dispatch_codex_account(None) == ("b-sub", "config-override")
    assert agy_accounts.resolve_dispatch_agy_account(None) == ("b", "config-override")

    # Explicit pin still wins over runtime default.
    assert attempt_boundary.resolve_dispatch_claude_account("a") == ("a", "explicit")
    assert codex_accounts.resolve_dispatch_codex_account("sub") == ("sub", "explicit")
    assert agy_accounts.resolve_dispatch_agy_account("a") == ("a", "explicit")

    # config_layer CLI reports effective values and override provenance.
    rc = config_cli.main(["show", "agent_defaults.yaml", "--overrides-only", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    entries = {row["key"]: row for row in payload[0]["entries"]}
    assert entries["accounts.claude.default"] == {
        "key": "accounts.claude.default",
        "value": "b",
        "source": "override:agent_defaults.yaml",
    }
    assert entries["accounts.codex.default"] == {
        "key": "accounts.codex.default",
        "value": "b-sub",
        "source": "override:agent_defaults.yaml",
    }
    assert entries["accounts.agy.default"] == {
        "key": "accounts.agy.default",
        "value": "b",
        "source": "override:agent_defaults.yaml",
    }

    # Removing the file restores packaged defaults.
    override_path.unlink()
    assert admission.default_account("claude") == ("a", "builtin")
    assert admission.default_account("codex") == ("sub", "builtin")
    assert admission.default_account("agy") == ("a", "builtin")


@pytest.mark.parametrize(
    ("yaml_body", "expected_key"),
    [
        ("accounts:\n  claude:\n    default: kk\n", "accounts.claude.default"),
        ("accounts:\n  codex:\n    default: api\n", "accounts.codex.default"),
        ("accounts:\n  agy:\n    default: z\n", "accounts.agy.default"),
    ],
)
def test_agent_defaults_rejects_api_key_or_unknown_account_as_fleet_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    yaml_body: str,
    expected_key: str,
) -> None:
    """Defect class: invalid or paid API-key account promoted to fleet default silently instead of failing loudly."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    override_path = _write_override(override_dir, "agent_defaults.yaml", yaml_body)

    with pytest.raises(ConfigOverrideError) as exc_info:
        admission.default_account("claude")
    assert str(override_path) in str(exc_info.value)
    assert exc_info.value.key_path == expected_key


def test_agent_defaults_override_updates_adapter_and_provider_model_defaults_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hardcoded model/effort/alias literals in adapters or providers bypass agent_defaults.yaml."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    monkeypatch.delenv("LEARN_UK_AGY_MODEL", raising=False)
    monkeypatch.delenv("LEARN_UK_GROK_BUILD_EFFORT", raising=False)

    assert ClaudeAdapter.default_model == "claude-sonnet-5-5"
    assert AgyAdapter.default_model == "gemini-4-hydrogen-medium"
    assert DeepSeekAdapter.default_model == "deepseek-v4.1-flash"
    assert GrokBuildAdapter.default_model == "grok-4.7"
    assert opencode_provider.endpoint(None) == "deepseek"
    assert dispatch_cli._agent_aliases()["sol"] == "codex"
    assert ukrainian_seats.anthropic_ukrainian_model() == "claude-opus-5-5"

    override_path = _write_override(
        override_dir,
        "agent_defaults.yaml",
        (
            "agents:\n"
            "  claude:\n"
            "    default_model: claude-opus-5-5\n"
            "    default_effort: medium\n"
            "  agy:\n"
            "    default_model: gemini-4-neon-high\n"
            "  grok:\n"
            "    default_model: grok-4.7\n"
            "    default_effort: medium\n"
            "    allowed_models: [grok-4.7, grok-4.8]\n"
            "claude_advisor:\n"
            "  advisor_model: opus\n"
            "  advised_model: claude-opus-5-5\n"
            "  advised_on_request_model: claude-haiku-5-5\n"
            "opencode:\n"
            "  default_endpoint: openrouter\n"
            "agent_aliases:\n"
            "  sol: codex\n"
            "  gemini: agy\n"
            "  deepseek: opencode\n"
            "  neon: agy\n"
        ),
    )

    assert ClaudeAdapter.default_model == "claude-opus-5-5"
    assert ClaudeAdapter().default_effort == "medium"
    assert AgyAdapter.default_model == "gemini-4-neon-high"
    assert GrokBuildAdapter.default_effort == "medium"
    assert registry.get_agent_entry("claude")["default_model"] == "claude-opus-5-5"
    assert opencode_provider.endpoint(None) == "openrouter"
    assert dispatch_cli._agent_aliases()["neon"] == "agy"

    spec_opus = TaskSpec(
        "t1", "claude", "claude-opus-5-5", None, "workspace-write", tmp_path, tmp_path / "p", tmp_path / "f"
    )
    assert claude_provider.advisor_enabled(spec_opus) is True

    override_path.unlink()
    assert ClaudeAdapter.default_model == "claude-sonnet-5-5"
    assert AgyAdapter.default_model == "gemini-4-hydrogen-medium"
    assert opencode_provider.endpoint(None) == "deepseek"
    assert "neon" not in dispatch_cli._agent_aliases()
    assert claude_provider.advisor_enabled(spec_opus) is False


def test_routing_defaults_fallbacks_and_failover_load_through_config_layer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: routing_defaults.yaml, agent_fallback_substitutions.yaml, or agent_runtime_failover.yaml bypass config_layer."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    monkeypatch.delenv(failover.FAILOVER_CONFIG_ENV, raising=False)

    rd_path = _write_override(
        override_dir,
        "routing_defaults.yaml",
        "handoff:\n  default: [codex, claude]\n",
    )
    fb_path = _write_override(
        override_dir,
        "agent_fallback_substitutions.yaml",
        "dispatch_fallbacks:\n  claude: agy\n",
    )
    fo_path = _write_override(
        override_dir,
        "agent_runtime_failover.yaml",
        (
            "default_cooldown_ttl_s: 120\n"
            "chains:\n"
            "  codex:\n"
            "    routes:\n"
            "      - provider: codex\n"
            "      - provider: codex\n"
            "        model: gpt-6.1-terra\n"
        ),
    )

    assert routing_policy.resolve_job("implement")["handoff"] == ["codex", "claude"]
    assert target_admission._load_fallbacks(machinery_path("config/agent_fallback_substitutions.yaml"))["claude"] == "agy"
    chain = failover.load_failover_chain("codex", effective_model="gpt-6.2-sol")
    assert chain is not None
    assert chain.cooldown_ttl_s == 120
    assert [r.model for r in chain.routes] == ["gpt-6.2-sol", "gpt-6.1-terra"]

    # Removing overrides restores packaged defaults.
    rd_path.unlink()
    fb_path.unlink()
    fo_path.unlink()
    assert routing_policy.resolve_job("implement")["handoff"] == ["cursor", "codex"]
    assert target_admission._load_fallbacks(machinery_path("config/agent_fallback_substitutions.yaml"))["claude"] == "codex"
    assert failover.load_failover_chain("codex", effective_model="gpt-6.2-sol") is None
