"""Tests for live runtime overrides of models, review ladders, routing, and default accounts (agentic-machinery/machinery#2358).

Each test names the defect class it catches (docs/best-practices/test-quality.md).
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from lu_machinery import host_context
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
from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError, load_config
from lu_machinery.config_layer import cli as config_cli
from lu_machinery.dispatcher import admission, checks
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.dispatcher.providers import agy as agy_provider
from lu_machinery.dispatcher.providers import opencode as opencode_provider
from lu_machinery.fleet import routing_policy
from lu_machinery.fleet.claude_account_lane import ClaudeAccount
from lu_machinery.lint import lint_model_catalog
from lu_machinery.review import reviewer_scheduler, ukrainian_seats
from lu_machinery.review.model_catalog import load_model_catalog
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

    # Exercise both a profile removal and a restore while the same resolver stays warm.
    inputs = ResolverInputs(
        author_model="claude-opus-5-5", review_profile="code", risk="high", structural=True,
        claude_account=ClaudeAccount("a", "builtin"),
    )
    native = "gemini-4-neon-high"
    assert "code" in REVIEW_CANDIDATES[native].review_profiles
    baseline = resolve_reviewer(inputs, recent_review_counts={})
    assert baseline.selected is not None

    def override(profiles: str) -> Path:
        return _write_override(
            override_dir, "model_catalog.yaml",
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
            f"        review_profiles: [{profiles}]\n",
        )

    override("ukrainian")
    assert "code" not in REVIEW_CANDIDATES[native].review_profiles
    assert REVIEW_CANDIDATES["openai_astra_reviewer"].formal_review_eligible is False
    excluded = resolve_reviewer(inputs, recent_review_counts={})
    assert excluded.selected is not None and excluded.selected.name == "gemini-4-neon-high-b"
    with pytest.raises(ValueError, match="review_profile_refused"):
        checks.check_model_admission("agy", native, "read-only", {"review_profile": "code"}, b"Review")

    override_path = override("code, infra, ukrainian")
    res = resolve_reviewer(inputs, recent_review_counts={})
    assert res.selected is not None and res.selected.name == native
    assert res.selected.concrete_model == "gemini-4-neon"
    checks.check_model_admission("agy", native, "read-only", {"review_profile": "code"}, b"Review")

    override("ukrainian")
    override_path.unlink()
    assert "code" in REVIEW_CANDIDATES[native].review_profiles
    assert REVIEW_CANDIDATES["openai_astra_reviewer"].formal_review_eligible is True
    restored = resolve_reviewer(inputs, recent_review_counts={})
    assert restored.selected is not None and restored.selected.name == baseline.selected.name


def test_catalog_override_with_the_roles_from_before_the_seat_move_keeps_dispatch_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Defect class: a host override written before Opus 5.6 took the Ukrainian seat stops every dispatch."""
    override_dir = _make_override_dir(tmp_path)
    _write_override(override_dir, "model_catalog.yaml", """
models:
  claude-opus-5-6:
    roles: [orchestration, architecture, agentic_coding, standard_review, critical_review, security_review]
""")
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    candidate = REVIEW_CANDIDATES["claude-opus-5-6"]
    assert candidate.review_profiles == {"code", "infra"}
    assert "Remove the models.claude-opus-5-6 block from the host override" in caplog.text
    code = resolve_reviewer(ResolverInputs(author_model="gemini-4-neon-high", risk="critical", claude_account=ClaudeAccount("a", "builtin")))
    assert "claude-opus-5-6" in {row.name for row in code.trace if row.status != "excluded"}


def test_a_packaged_catalog_with_a_roleless_ukrainian_route_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: the exception for old host overrides also hides a mistake in the versioned catalog."""
    catalog = yaml.safe_load(machinery_path("config/model_catalog.yaml").read_text(encoding="utf-8"))
    catalog["models"]["claude-opus-5-6"]["roles"].remove("ukrainian_review")
    path = tmp_path / "model_catalog.yaml"
    path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    overrides = _make_override_dir(tmp_path)
    _write_override(overrides, "model_catalog.yaml", yaml.safe_dump({"models": {"claude-opus-5-6": {"roles": catalog["models"]["claude-opus-5-6"]["roles"]}}}))
    with pytest.raises(ConfigOverrideError, match="not an eligible Ukrainian review route"):
        load_config("model_catalog.yaml", base_path=path, override_dir=overrides)
    with patch("sys.argv", ["lint_model_catalog", "--catalog", str(path), "--as-of", str(catalog["reviewed_on"])]):
        assert lint_model_catalog.main() == 1
    assert "not an eligible Ukrainian review route" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("fault", [
    {"seats": {"anthropic_authority": {"routes": {"native": {"review_profiles": ["code", "infra", "ukrainian"]}}}}},
    {"seats": {"anthropic_authority": {"routes": {"native": {"route": "codex"}}}}},
    {"models": {"claude-opus-5-6": {"family": "openai"}}},
], ids=["asks-for-the-route", "wrong-endpoint", "wrong-family"])
def test_the_old_roles_exception_hides_no_other_fault_of_the_override(tmp_path: Path, fault: dict[str, Any]) -> None:
    """Defect class: an override that lacks the role gets a second mistake accepted, because the check that finds it is gone."""
    fault.setdefault("models", {}).setdefault("claude-opus-5-6", {})["roles"] = [
        "orchestration", "architecture", "agentic_coding", "standard_review", "critical_review", "security_review",
    ]
    path = _write_override(_make_override_dir(tmp_path), "model_catalog.yaml", yaml.safe_dump(fault))
    with pytest.raises(ConfigOverrideError, match="not an eligible Ukrainian review route"):
        load_config("model_catalog.yaml", override_dir=path.parent)


def test_a_bad_account_edit_beside_the_old_roles_keeps_the_last_valid_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the old-roles exception raises an untyped refusal, and a warm reader loses its valid catalog."""
    override: dict[str, Any] = {"models": {"claude-opus-5-6": {"roles": [
        "orchestration", "architecture", "agentic_coding", "standard_review", "critical_review", "security_review",
    ]}}}
    path = _write_override(_make_override_dir(tmp_path), "model_catalog.yaml", yaml.safe_dump(override))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(path.parent))
    warm = load_model_catalog()
    invocation = "python -m lu_machinery.dispatch dispatch --agent agy --agy-account nobody --model {wire_id} --effort high"
    override["seats"] = {"google_bounded": {"routes": {"native_b": {"invocation": invocation}}}}
    path.write_text(yaml.safe_dump(override), encoding="utf-8")
    with pytest.raises(ConfigOverrideError, match="agy_account_unknown"):
        load_config("model_catalog.yaml")
    assert load_model_catalog()["seats"] == warm["seats"]


def test_model_catalog_override_updates_agy_wire_model_and_model_families(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: agy.transport_model or checks._model_families reads packaged YAML directly and ignores overrides."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    assert agy_provider.transport_model("claude-opus-5-5") == "claude-opus-5-5-high"

    override_path = _write_override(
        override_dir,
        "model_catalog.yaml",
        (
            "models:\n"
            "  claude-opus-5-5:\n"
            "    routing_wire_ids:\n"
            "      agy: claude-opus-5-5-medium\n"
        ),
    )

    assert agy_provider.transport_model("claude-opus-5-5") == "claude-opus-5-5-medium"
    assert checks._model_families()["claude-opus-5-5-medium"] == "anthropic"

    override_path.unlink()
    assert agy_provider.transport_model("claude-opus-5-5") == "claude-opus-5-5-high"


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

    # Resolver account buckets must agree with dispatch defaults under codex/agy overrides (no divergence).
    assert reviewer_scheduler.codex_account_key(REVIEW_CANDIDATES["openai_astra_reviewer"]) == "codex:b"
    assert reviewer_scheduler.agy_account_key(REVIEW_CANDIDATES["gemini-4-neon-high"]) == "agy:gemini:b"

    # Removing the file restores packaged defaults.
    override_path.unlink()
    assert admission.default_account("claude") == ("a", "builtin")
    assert admission.default_account("codex") == ("sub", "builtin")
    assert admission.default_account("agy") == ("a", "builtin")
    assert reviewer_scheduler.codex_account_key(REVIEW_CANDIDATES["openai_astra_reviewer"]) == "codex:a"
    assert reviewer_scheduler.agy_account_key(REVIEW_CANDIDATES["gemini-4-neon-high"]) is None


@pytest.mark.parametrize(
    ("yaml_body", "expected_key"),
    [
        ("accounts:\n  claude:\n    default: kk\n", "accounts.claude.default"),
        (
            "accounts:\n  claude:\n    subscription_labels: [a, kk]\n    default: kk\n",
            "accounts.claude.subscription_labels",
        ),
        ("accounts:\n  codex:\n    default: api\n", "accounts.codex.default"),
        (
            "accounts:\n  codex:\n    subscription_accounts: [sub, api]\n    default: api\n",
            "accounts.codex.subscription_accounts",
        ),
        ("accounts:\n  agy:\n    default: z\n", "accounts.agy.default"),
        (
            "opencode:\n  openrouter_providers: [fireworks/eu]\n",
            "opencode.openrouter_providers[0]",
        ),
        (
            "agent_aliases:\n  codex: opencode\n",
            "agent_aliases.codex",
        ),
        (
            "agents:\n  grok:\n    allowed_models: [grok-4.6]\n",
            "agents.grok.allowed_models[0]",
        ),
        (
            "ukrainian_seats:\n  anthropic_model: claude-nonexistent-9\n",
            "ukrainian_seats.anthropic_model",
        ),
        (
            "ukrainian_seats:\n  anthropic_model: claude-haiku-5-5\n",
            "ukrainian_seats.anthropic_model",
        ),
        (
            "ukrainian_seats:\n  anthropic_model: claude-fable-5-1\n",
            "ukrainian_seats.anthropic_model",
        ),
        (
            "ukrainian_seats:\n  anthropic_model: gpt-6.2-sol\n",
            "ukrainian_seats.anthropic_model",
        ),
        (
            "merge_mode: replace\nschema_version: 1\naccounts:\n  claude:\n    default: a\n    subscription_labels: [a]\n    api_key_labels: [kk]\n  codex:\n    default: sub\n    bound_accounts: [b-sub]\n    subscription_accounts: [sub, b-sub]\n    aliases: {}\n  agy:\n    default: a\n    bound_accounts: [b]\nagents:\n  claude:\n    default_model: claude-opus-5-5\nopencode:\n  default_endpoint: deepseek\n  models:\n    deepseek: deepseek/deepseek-flash\n  openrouter_providers: [fireworks/us]\n  openrouter_variant: high\n  savant_default_effort: high\nukrainian_seats:\n  anthropic_model: claude-opus-5-5\nai_llm:\n  claude_model_ladder: [claude-opus-5-5]\n  agy_gemini_model: gemini-4-hydrogen-medium\nbridge: {}\ncodex_home: {}\nagent_aliases: {}\n",
            "agents",
        ),
    ],
)
def test_agent_defaults_rejects_api_key_or_unknown_account_as_fleet_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    yaml_body: str,
    expected_key: str,
) -> None:
    """Defect class: invalid/API-key fleet defaults, non-US OpenRouter providers, shadowed canonical agents, retired allowlists, or incomplete replace overrides pass schema validation."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    override_path = _write_override(override_dir, "agent_defaults.yaml", yaml_body)

    with pytest.raises(ConfigOverrideError) as exc_info:
        admission.default_account("claude")
    assert str(override_path) in str(exc_info.value)
    assert exc_info.value.key_path == expected_key


@pytest.mark.parametrize("account", [
    "aliases: {api: sub}",
    "aliases: {sub: b-sub}",
    "bound_accounts: [api, b-sub, b-api, b-sub]",
    "bound_accounts: [api, b-sub, b-api, '../other']",
])
def test_ambiguous_or_unsafe_account_identity_is_refused(tmp_path: Path, account: str) -> None:
    """A stored label must name a single route, never an alias that can redirect it."""
    directory = _make_override_dir(tmp_path)
    _write_override(directory, "agent_defaults.yaml", f"accounts:\n  codex:\n    {account}\n")
    with pytest.raises(ConfigOverrideError):
        load_config("agent_defaults.yaml", override_dir=directory)


def test_codex_dispatch_default_refuses_non_subscription_label_defense_in_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: codex dispatch default accepts an API-key route if default_account_setting returns one."""
    monkeypatch.setattr(
        "lu_machinery.config_layer.agent_defaults.default_account_setting",
        lambda agent, env=None: ("api", True),
    )
    with pytest.raises(codex_accounts.CodexAccountRefused, match="codex_account_default_not_subscription"):
        codex_accounts.resolve_dispatch_codex_account(None)


def test_load_config_dir_tolerates_default_devnull_mask_but_refuses_explicit_devnull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: sandbox /dev/null bind-mask on default host.v1.json breaks clean-env catalog loads, or explicit LU_HOST_CONTEXT=/dev/null silently falls back."""
    monkeypatch.setattr(host_context, "DEFAULT_PATH", Path(os.devnull))
    assert host_context.load_config_dir(env={}) == (None, False)
    with pytest.raises(host_context.HostContextError):
        host_context.load_config_dir(env={host_context.CONTEXT_ENV: os.devnull})


def test_agent_defaults_override_updates_adapter_and_provider_model_defaults_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hardcoded model/effort/alias literals in adapters or providers bypass agent_defaults.yaml."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    monkeypatch.delenv("LEARN_UK_AGY_MODEL", raising=False)
    monkeypatch.delenv("LEARN_UK_GROK_BUILD_EFFORT", raising=False)

    assert AgyAdapter.default_model == "gemini-4-hydrogen-medium"
    packaged_claude_effort = ClaudeAdapter.default_effort
    assert packaged_claude_effort != "medium"
    assert DeepSeekAdapter.default_model == "deepseek-v4.1-flash"
    assert GrokBuildAdapter.default_model == "xai-grok5"
    assert opencode_provider.endpoint(None) == "deepseek"
    assert dispatch_cli._agent_aliases()["sol"] == "codex"
    assert ukrainian_seats.anthropic_ukrainian_model() == "claude-opus-5-6"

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
            "    allowed_models: [grok-4.7]\n"
            "opencode:\n"
            "  default_endpoint: openrouter\n"
            "agent_aliases:\n"
            "  sol: codex\n"
            "  gemini: agy\n"
            "  deepseek: opencode\n"
            "  neon: agy\n"
        ),
    )

    assert AgyAdapter.default_model == "gemini-4-neon-high"
    assert GrokBuildAdapter.default_effort == "medium"
    assert registry.get_agent_entry("claude")["default_model"] == "claude-opus-5-5"
    assert ClaudeAdapter.default_model == "claude-opus-5-5"
    assert ClaudeAdapter.default_effort == ClaudeAdapter().default_effort == "medium"
    assert opencode_provider.endpoint(None) == "openrouter"
    assert dispatch_cli._agent_aliases()["neon"] == "agy"

    override_path.unlink()
    assert AgyAdapter.default_model == "gemini-4-hydrogen-medium"
    assert ClaudeAdapter.default_effort == packaged_claude_effort
    assert opencode_provider.endpoint(None) == "deepseek"
    assert "neon" not in dispatch_cli._agent_aliases()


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


def test_missing_registered_agent_cannot_fall_back_to_registry_literals(monkeypatch: pytest.MonkeyPatch) -> None:
    from lu_machinery.config_layer import agent_defaults

    config = agent_defaults.load_agent_defaults()
    agents = dict(config["agents"])
    del agents["muse"]
    monkeypatch.setattr(agent_defaults, "load_agent_defaults", lambda: {**config, "agents": agents})
    with pytest.raises(KeyError, match="muse"):
        registry.get_agent_entry("muse")


@pytest.mark.parametrize("field", ["default_model", "default_effort"])
def test_claude_adapter_names_a_missing_setting_instead_of_using_a_literal(field: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a literal in the Claude adapter hides a setting missing from agent_defaults.yaml."""
    from lu_machinery.config_layer import agent_defaults

    config = agent_defaults.load_agent_defaults()
    row = {key: value for key, value in config["agents"]["claude"].items() if key != field}
    monkeypatch.setattr(
        agent_defaults, "load_agent_defaults", lambda: {**config, "agents": {**config["agents"], "claude": row}}
    )
    with pytest.raises(KeyError, match=rf"agents\.claude\.{field}"):
        getattr(ClaudeAdapter, field)


def test_warm_adapters_and_acp_routes_do_not_keep_packaged_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lu_machinery.agent_runtime.adapters import acpx, glm, muse

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    previous = glm.GlmAdapter.default_model
    path = _write_override(directory, "agent_defaults.yaml", """
agents:
  glm: {default_model: vendor-widget, default_effort: medium}
  muse: {default_effort: low}
  deepseek: {default_effort: medium}
acpx:
  acpx-agy-shadow: {default_model: vendor-selector, fixed_effort: medium}
""")
    assert glm.GlmAdapter.default_model == registry.get_agent_entry("glm")["default_model"] == "vendor-widget"
    assert glm.GlmAdapter().default_effort == DeepSeekAdapter.default_effort == "medium"
    assert muse.MuseAdapter.default_effort == "low"
    assert acpx.ACPX_SUPPORTED_PARTICIPANTS["agy"]["model"] == acpx.AcpxAgyShadowAdapter.fixed_model == "vendor-selector"
    assert acpx.ACPX_PARTICIPANT_EFFORTS["agy"] == acpx.AcpxAgyShadowAdapter.fixed_effort == "medium"
    # Admission only takes plain dictionary rows from the live registry.
    assert "vendor-selector" in target_admission._gate_names(["agy"], [])[1]
    path.unlink()
    assert glm.GlmAdapter.default_model == previous


def test_agy_display_alias_refreshes_without_reimport_and_cannot_unretire_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    target = AgyAdapter.default_model
    label = "Example Selector (Demo)"
    assert AgyAdapter.resolve_model_slug(label) is None
    catalog = load_model_catalog()
    retired = next(name for name, row in catalog["models"].items() if row["lifecycle"] == "retired")
    path = _write_override(directory, "model_catalog.yaml", yaml.safe_dump({
        "agy": {"legacy_aliases": {label: target, "Old Selector": retired}},
    }))
    assert AgyAdapter.resolve_model_slug(label) == target
    assert AgyAdapter.is_legacy_model_alias(label)
    with pytest.raises(ValueError, match="retired"):
        AgyAdapter.resolve_model_slug("Old Selector")
    path.unlink()
    assert AgyAdapter.resolve_model_slug(label) is None


def test_bridge_and_ai_llm_defaults_follow_overrides_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a model or effort literal in the bridge or ai_llm ignores agent_defaults.yaml."""
    from lu_machinery.ai_agent_bridge import _cli, _dispatch_wrappers, _opencode, routing_guard
    from lu_machinery.ai_llm import claude_call, codex_call, fallback

    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    _write_override(
        override_dir,
        "agent_defaults.yaml",
        (
            "agents:\n"
            "  codex: {default_model: gpt-6.3-astra, default_effort: low}\n"
            "  claude: {default_model: claude-opus-5-5}\n"
            "acpx:\n"
            "  acpx-pool-shadow: {default_model: poolside/laguna-xs-2.1}\n"
            "  acpx-glm-shadow: {default_model: glm-5.3-flash}\n"
            "  acpx-gemma-shadow: {default_model: google-ais/gemma-test}\n"
            "opencode:\n"
            "  effort_variants: {low: high}\n"
            "ai_llm: {claude_effort: medium, agy_gemini_model: gemini-4-neon-high}\n"
            "bridge: {deep_review_effort: low, glm_advisory_effort: low}\n"
        ),
    )

    assert _cli._build_parser().parse_args(["review-deep", "1"]).effort == "low"
    monkeypatch.setattr(_dispatch_wrappers, "product_root", lambda: tmp_path)
    command = _dispatch_wrappers.build_review_deep_command(
        "1", tmp_path / "prompt.md", "low", pr={"headRefName": "topic", "headRefOid": "a" * 40}
    )
    assert command[command.index("--model") + 1] == "claude-opus-5-5"
    assert _opencode.pool_model() == "poolside/poolside/laguna-xs-2.1"
    assert _opencode.glm_model() == "zai/glm-5.3-flash"
    assert _opencode.gemma_model() == "google-ais/gemma-test"
    assert _opencode._resolve_opencode_effort(lane="ask-gemma", effort="low")[0] == "high"
    with monkeypatch.context() as patched:
        # The catalog refuses every GLM name first; reach the guard's own hint.
        patched.setattr("lu_machinery.review.model_catalog.retired_model_refusal", lambda *_args, **_kwargs: None)
        with pytest.raises(routing_guard.RoutingGuardError, match=r"--model gpt-6\.3-astra"):
            routing_guard.assert_model_routing_allowed("openrouter/z-ai/glm-9", context="test")

    assert fallback.AGY_GEMINI_MODEL == "gemini-4-neon-high"
    assert [(rung.model, rung.cli) for rung in fallback.build_gemini_ladder()] == [("gemini-4-neon-high", "agy-cli")]
    efforts: dict[str, Any] = {}
    for module, call in (
        (claude_call, claude_call.call_claude_with_fallback),
        (codex_call, codex_call.call_codex_with_fallback),
    ):
        monkeypatch.setattr(
            module, "call_agent_with_fallback", lambda **kwargs: efforts.update({kwargs["agent_name"]: kwargs["effort"]})
        )
        call("prompt", task_name="test")
    assert efforts == {"claude": "medium", "codex": "low"}


def test_glm_advisory_ask_uses_the_configured_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the GLM advisory default is a literal, or it leaks into ordinary asks."""
    from lu_machinery.ai_agent_bridge import _opencode
    from lu_machinery.config_layer import agent_defaults

    config = agent_defaults.load_agent_defaults()
    monkeypatch.setattr(
        agent_defaults,
        "load_agent_defaults",
        lambda: {**config, "bridge": {**config["bridge"], "glm_advisory_effort": "low"}},
    )
    monkeypatch.setattr(_opencode, "require_core_or_exit", lambda _verb: None)
    monkeypatch.setattr(_opencode, "_assert_glm_egress_allowed", lambda: None)
    monkeypatch.setattr(_opencode, "resolve_model_selection", lambda **_kwargs: "admitted-model")
    variants: list[str] = []
    monkeypatch.setattr(
        _opencode, "_enqueue_opencode_ask", lambda *_args, variant, **_kwargs: variants.append(variant) or "job"
    )
    for msg_type in ("advisory", "query"):
        _opencode.ask_glm("question", "t", msg_type=msg_type)
    assert variants == ["minimal", _opencode.GLM_DEFAULT_VARIANT]


@pytest.mark.parametrize(
    "key",
    [
        "bridge.deep_review_effort",
        "bridge.glm_advisory_effort",
        "ai_llm.claude_effort",
        "codex_home.config.model",
        "codex_home.config.agents.default_subagent_reasoning_effort",
        "codex_home.profiles.sol_coder_high.sandbox",
    ],
)
def test_complete_replacement_without_a_required_setting_names_it(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a setting missing from the configuration is replaced by a value in code."""
    from lu_machinery.config_layer import agent_defaults

    data = yaml.safe_load(machinery_path("config/agent_defaults.yaml").read_text(encoding="utf-8"))
    *parents, leaf = key.split(".")
    row = data
    for parent in parents:
        row = row[parent]
    del row[leaf]
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    _write_override(override_dir, "agent_defaults.yaml", yaml.safe_dump({"merge_mode": "replace", **data}))
    with pytest.raises(ConfigOverrideError) as error:
        agent_defaults.load_agent_defaults()
    assert error.value.key_path == key


@pytest.mark.parametrize(
    ("config", "override"),
    [
        ("agent_defaults.yaml", "opencode:\n  models:\n    subq: subq/another-model\n"),
        ("model_catalog.yaml", "models:\n  {savant}:\n    family: SubQuadratic\n"),
    ],
    ids=["endpoint", "catalog-family"],
)
def test_no_override_lifts_the_savant_restriction(
    config: str, override: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: an accepted override lifts the data restriction, or breaks the dispatcher's import of the name."""
    from lu_machinery.ai_agent_bridge import routing_guard

    savant = routing_guard.savant_model()
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    _write_override(override_dir, config, override.format(savant=savant))
    routing_guard.savant_model.cache_clear()
    assert savant == routing_guard.SAVANT_MODEL
    with pytest.raises(routing_guard.RoutingGuardError, match="savant_transport_refused"):
        routing_guard.assert_model_routing_allowed(f"subq/{savant}", context="test")
    with pytest.raises(routing_guard.RoutingGuardError, match="savant_data_class_refused"):
        routing_guard.assert_model_routing_allowed(savant, context="test", transport="opencode/subq")


def test_dispatch_turn_tracks_the_exact_agy_wire_on_both_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the origin and peer disagree after a selector change or accept an unpinned turn."""
    from lu_machinery.dispatcher import agy_sandbox, placement

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    monkeypatch.setattr(agy_accounts, "resolve_dispatch_agy_account", lambda explicit: ("b", "explicit"))
    monkeypatch.setattr(agy_accounts, "default_state_projected", lambda: False)
    monkeypatch.setattr(agy_accounts, "agy_account_env", lambda *_: {})
    monkeypatch.setattr(agy_sandbox, "account_unavailable", lambda: None)
    monkeypatch.setattr(admission, "_agy_pool_held", lambda *_: False)
    catalog = load_model_catalog()
    model = catalog["seats"]["google_bounded"]["model_id"]
    row = catalog["models"][model]
    previous = row["routing_wire_ids"]["agy"]
    wire = "vendor-turn-99-high"
    _write_override(directory, "model_catalog.yaml", json.dumps({"models": {model: {
        "aliases": [*row.get("aliases", []), wire], "routing_wire_ids": {"agy": wire},
    }}}))
    task, nonce = "turn-example", "a" * 32

    def on_peer(pin: str, **extra: Any) -> dict:
        request = dict(version=1, task_id=task, run_nonce=nonce, mode="workspace-write", agent="agy", model=pin,
                       effort=None, provider=None, claude_account=None, codex_account=None, recipient=None,
                       agy_account="b", agy_inputs=[], options={"placement_github_networks": "[]"},
                       orchestrator={"stream": "epic:9"}, **dict.fromkeys(placement.PLACED_DEADLINES, 300))
        return placement.validate_request({"spec": json.dumps({**request, **extra}).encode(), "prompt": b"go"}, task, nonce)

    assert admission.agy_account("agy", "b", mode="orchestrator", model=wire) == {"agy_account": "b"}
    assert on_peer(wire)["model"] == wire
    for pin, extra in ((previous, {}), (model, {}), (wire, {"provider": "other"})):
        with pytest.raises(agy_accounts.AgyAccountRefused):
            admission.agy_account("agy", "b", mode="orchestrator", model=pin, **extra)
        with pytest.raises(placement.PlacementError):
            on_peer(pin, **extra)
    with pytest.raises(agy_accounts.AgyAccountRefused):
        admission.agy_account("agy", "b", mode="orchestrator", model=wire, paced=True)


def test_native_advisor_follows_the_mechanical_seat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: changing the mechanical worker leaves the old model eligible for the advisor."""
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.dispatcher.types import TaskSpec

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    catalog = load_model_catalog()
    previous = catalog["seats"]["mechanical_worker"]["model_id"]
    model = "vendor-helper-77"
    _write_override(directory, "model_catalog.yaml", json.dumps({
        "models": {model: {**catalog["models"][previous], "routing_wire_ids": {"native_claude": model}}},
        "seats": {"mechanical_worker": {"model_id": model}},
    }))
    for pin, expected in ((previous, False), (model, True)):
        spec = TaskSpec("helper", "claude", pin, None, "workspace-write", tmp_path, tmp_path / "p", tmp_path / "f",
                        options={"advisor": "opus"})
        assert claude.advisor_enabled(spec) is expected


def test_dispatch_catalog_rejects_missing_trial_pin(tmp_path: Path) -> None:
    """Defect class: an incomplete catalog reaches the short-rules gate without an exact model."""
    catalog = yaml.safe_load(machinery_path("config/model_catalog.yaml").read_text(encoding="utf-8"))
    del catalog["execution_routing"]["short_rules"]
    path = tmp_path / "model_catalog.yaml"
    path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    with pytest.raises(ConfigOverrideError, match=r"model_catalog.yaml.*execution_routing.short_rules"):
        load_config(path.name, base_path=path, override_dir=_make_override_dir(tmp_path))


def test_grok_review_uses_the_seat_effort_even_after_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the provider or receipt canary freezes the required effort, or substitutes the agent default."""
    from lu_machinery.dispatcher.providers import grok
    from lu_machinery.dispatcher.types import TaskSpec

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    monkeypatch.setattr(grok, "formal_review_admitted", lambda: True)
    # The seat still names the closed model, which the provider no longer starts.
    monkeypatch.setattr("lu_machinery.config_layer.agent_defaults.grok_allowed_models", lambda: frozenset({"grok-4.7"}))
    seat = load_model_catalog()["seats"]["xai_reviewer"]
    prior = seat["routes"]["native"]["effort"]
    _write_override(directory, "model_catalog.yaml", "seats:\n  xai_reviewer:\n    routes:\n      native: {effort: medium}\n")
    spec = TaskSpec("check", "grok", seat["model_id"], prior, "read-only", tmp_path, tmp_path / "p", tmp_path / "f",
                    options={"pr": "42", "dry_run": "True"})
    with pytest.raises(ValueError, match="grok_review_effort_refused"):
        grok.build(spec, {})
    argv = grok.build(replace(spec, effort="medium"), {}).argv
    assert argv[argv.index("--effort") + 1] == grok.REVIEW_EFFORT == "medium"


def test_intake_uses_the_classification_seat_for_call_and_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An imported triage runner can call or record the previous classifier after a seat change."""
    from lu_machinery.intake import triage

    directory = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(directory))
    catalog = load_model_catalog()
    previous = catalog["seats"]["mechanical_worker"]["model_id"]
    model = "example-classifier-88"
    _write_override(directory, "model_catalog.yaml", json.dumps({
        "models": {model: {**catalog["models"][previous], "routing_wire_ids": {"native_claude": model}}},
        "seats": {"mechanical_worker": {"model_id": model}},
    }))
    calls = []

    def answer(provider: str, pin: str, prompt: str, timeout: float) -> str:
        calls.append((provider, pin))
        return json.dumps(dict(impact="LOW", affects_us="no", one_line_summary="Example.", suggested_action="Read."))

    item = triage.IntakeItem("feed:event", "Example", "", "source", "topic", (), "low", "summary", "collector")
    verdicts, _ = triage.triage_items([item], llm_runner=answer)
    assert calls == [("claude", model)]
    assert verdicts[item.event_key].model == model


def test_catalog_requires_transport_probe_effort(tmp_path: Path) -> None:
    """A missing probe effort must fail by name before a transport call can use an implicit default."""
    catalog = yaml.safe_load(machinery_path("config/model_catalog.yaml").read_text(encoding="utf-8"))
    catalog["execution_routing"].setdefault("codex_transport_health", {}).pop("effort", None)
    path = tmp_path / "model_catalog.yaml"
    path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    with pytest.raises(ConfigOverrideError, match=r"model_catalog.yaml.*execution_routing.codex_transport_health.effort"):
        load_config(path.name, base_path=path, override_dir=_make_override_dir(tmp_path))


def test_product_policy_opus_import_tracks_the_admitted_ukrainian_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Installed policy consumers still import OPUS and must see the seat used for eligibility."""
    monkeypatch.setattr(ukrainian_seats, "anthropic_ukrainian_model", lambda: "example-ukrainian-reviewer")
    from lu_machinery.review.ukrainian_seats import OPUS

    assert ukrainian_seats.eligible_ukrainian_seat("claude", "anthropic", OPUS)


def test_product_stub_ceiling_matches_written_v2_policy() -> None:
    """The consumer serializes the whole ceiling. Omitting a seat silently denies it only in the stub."""
    from dataclasses import asdict

    from lu_machinery.orchestration import product_policy
    from tests.orchestration.test_dispatch_admission import _v2_policy_doc

    seats = [asdict(seat) for seat in product_policy._V2_REVIEW_SEAT_CEILING]
    stub = product_policy.parse_policy(_v2_policy_doc(seats=seats))
    assert stub == product_policy.parse_policy(_v2_policy_doc())
    assert stub.is_ukrainian_review_seat(
        "claude", "anthropic", model=ukrainian_seats.OPUS, transport="native_claude", sources_available=True,
    )
