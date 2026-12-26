"""Live accessors for ``agent_defaults.yaml`` through ``config_layer``.

Reads packaged defaults merged with any active runtime override file on disk,
using a content-validated cache so operational edits take effect immediately with
zero restart while hot paths avoid repeated YAML parses.
"""

from __future__ import annotations

import os
from collections.abc import Callable, ItemsView, Iterator, Mapping
from typing import Any

from lu_machinery.config_layer.loader import (
    PACKAGED_SOURCE,
    ConfigResolution,
    clear_runtime_cache,
    load_runtime_config,
)

AGENT_DEFAULTS_CONFIG = "agent_defaults.yaml"


class LiveDefault[T]:
    """Non-data descriptor that resolves a live config default on class or instance access.

    Allows ``Adapter.default_model`` and ``self.default_model`` to both read
    live runtime overrides without breaking ``monkeypatch.setattr`` on either
    the class or an instance.
    """

    def __init__(self, getter: Callable[[], T]) -> None:
        self._getter = getter

    def __get__(self, obj: object, objtype: type | None = None) -> T:
        return self._getter()


class LiveMapping[T](Mapping[str, T]):
    """A read-only view for callers that import a mapping once and reuse it."""

    def __init__(self, getter: Callable[[], Mapping[str, T]]) -> None:
        self._getter = getter

    def __getitem__(self, key: str) -> T:
        return self._getter()[key]

    def items(self) -> ItemsView[str, T]:
        # Take one snapshot for the whole operation, including command construction.
        return self._getter().items()

    def __iter__(self) -> Iterator[str]:
        return iter(self._getter())

    def __len__(self) -> int:
        return len(self._getter())


def load_agent_defaults_resolution(*, env: Mapping[str, str] | None = None) -> ConfigResolution:
    """Return the validated :class:`ConfigResolution` for ``agent_defaults.yaml``."""
    return load_runtime_config(AGENT_DEFAULTS_CONFIG, env=env)


def clear_cache() -> None:
    """Forget the validated snapshot for a new configuration session."""
    clear_runtime_cache(AGENT_DEFAULTS_CONFIG)


def load_agent_defaults(*, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return the validated effective data dict for ``agent_defaults.yaml``."""
    data = load_agent_defaults_resolution(env=env).data
    assert isinstance(data, dict)
    return data


def default_account_setting(
    agent: str,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, bool]:
    """Return ``(default_label, is_runtime_override)`` for ``agent`` (``claude``, ``codex``, ``agy``)."""
    res = load_agent_defaults_resolution(env=env)
    label = str(res.data["accounts"][agent]["default"])
    source = res.sources.get(f"accounts.{agent}.default", PACKAGED_SOURCE)
    return label, source != PACKAGED_SOURCE


def configured_agents() -> dict[str, dict[str, Any]]:
    """Include the direct-only ACP seats without advertising them as providers."""
    config = load_agent_defaults()
    return {**config["agents"], **config["acpx"]}


def agent_settings(agent: str) -> dict[str, Any]:
    """Require a configured row even for direct-only or historical seats."""
    try:
        return configured_agents()[agent]
    except KeyError as exc:
        raise KeyError(f"{AGENT_DEFAULTS_CONFIG}: missing agent {agent}") from exc


def _required_setting(agent: str, field: str) -> str:
    value = agent_settings(agent).get(field)
    if not isinstance(value, str) or not value.strip():
        raise KeyError(f"{AGENT_DEFAULTS_CONFIG}: agents.{agent}.{field}")
    return value


def agent_default_model(agent: str, *, field: str = "default_model") -> str:
    return _required_setting(agent, field)


def agent_default_effort(agent: str) -> str:
    return _required_setting(agent, "default_effort")


def agy_default_model() -> str:
    """Return the effective AGY default model (env override first, else ``agent_defaults.yaml``)."""
    env_val = os.environ.get("LEARN_UK_AGY_MODEL")
    if env_val:
        return env_val
    return agent_default_model("agy")


def grok_allowed_models() -> frozenset[str]:
    """Return the admitted native Grok model IDs from ``agent_defaults.yaml``."""
    entry = load_agent_defaults()["agents"]["grok"]
    return frozenset(str(m) for m in entry["allowed_models"])


def grok_default_model() -> str:
    """Return the native Grok default model from ``agent_defaults.yaml``."""
    return agent_default_model("grok")


def grok_default_effort() -> str:
    """Return the native Grok default effort (env override first, else ``agent_defaults.yaml``)."""
    env_val = os.environ.get("LEARN_UK_GROK_BUILD_EFFORT")
    if env_val:
        return env_val
    return agent_default_effort("grok")


def wire_models(agent: str) -> dict[str, str]:
    """Map catalog IDs to the provider routes used by OpenCode."""
    return dict(agent_settings(agent)["wire_models"])


def opencode_variant(effort: str) -> str:
    variants: dict[str, str] = opencode_settings()["effort_variants"]
    return variants.get(effort, effort)


def opencode_settings() -> dict[str, Any]:
    """Return the ``opencode`` section of ``agent_defaults.yaml``."""
    cfg = load_agent_defaults()["opencode"]
    assert isinstance(cfg, dict)
    return cfg


def ukrainian_anthropic_model() -> str:
    """Return the admitted Anthropic Ukrainian review model ID."""
    return str(load_agent_defaults()["ukrainian_seats"]["anthropic_model"])


def claude_model_ladder() -> tuple[str, ...]:
    """Return the ai_llm Claude fallback model ladder."""
    return tuple(str(m) for m in load_agent_defaults()["ai_llm"]["claude_model_ladder"])


def ai_llm_claude_effort() -> str:
    """Return the ai_llm default effort for Claude calls."""
    return str(load_agent_defaults()["ai_llm"]["claude_effort"])


def bridge_effort(field: str) -> str:
    """Return one ``bridge`` effort default, such as ``deep_review_effort``."""
    return str(load_agent_defaults()["bridge"][field])


def codex_home_settings() -> dict[str, Any]:
    """Return the approved Codex home: its ``config`` settings and ``profiles`` roles."""
    settings: dict[str, Any] = load_agent_defaults()["codex_home"]
    return settings


def agy_gemini_model() -> str:
    """Return the ai_llm primary AGY Gemini model."""
    return str(load_agent_defaults()["ai_llm"]["agy_gemini_model"])


def agent_aliases() -> dict[str, str]:
    """Return dispatcher CLI agent alias mapping (e.g. ``sol`` -> ``codex``)."""
    return {str(k): str(v) for k, v in load_agent_defaults()["agent_aliases"].items()}
