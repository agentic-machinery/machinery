"""Live accessors for ``agent_defaults.yaml`` through ``config_layer``.

Reads packaged defaults merged with any active runtime override file on disk,
using a stat-validated cache so operational edits take effect immediately with
zero restart while hot paths avoid repeated YAML parses.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from lu_machinery.config_layer.loader import (
    PACKAGED_SOURCE,
    ConfigResolution,
    load_config,
    packaged_config_path,
    resolve_override_dir,
)

AGENT_DEFAULTS_CONFIG = "agent_defaults.yaml"

_CACHE_LOCK = threading.Lock()
_CACHE_KEY: tuple[Any, ...] | None = None
_CACHE_VALUE: ConfigResolution | None = None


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


def _stat_sig(path: Path) -> tuple[bool, int, int, int, int, int]:
    try:
        st = path.lstat()
    except OSError:
        return (False, 0, 0, 0, 0, 0)
    return (True, st.st_ino, st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns)


def load_agent_defaults_resolution(*, env: Mapping[str, str] | None = None) -> ConfigResolution:
    """Return the validated :class:`ConfigResolution` for ``agent_defaults.yaml``."""
    global _CACHE_KEY, _CACHE_VALUE
    if env is not None:
        return load_config(AGENT_DEFAULTS_CONFIG, env=env)
    packaged = packaged_config_path(AGENT_DEFAULTS_CONFIG)
    resolved_dir, allow_user = resolve_override_dir()
    key = (
        str(packaged),
        _stat_sig(packaged),
        str(resolved_dir) if resolved_dir is not None else None,
        allow_user,
        _stat_sig(resolved_dir) if resolved_dir is not None else None,
        _stat_sig(resolved_dir / AGENT_DEFAULTS_CONFIG) if resolved_dir is not None else None,
    )
    with _CACHE_LOCK:
        if key == _CACHE_KEY and _CACHE_VALUE is not None:
            return _CACHE_VALUE
    res = load_config(AGENT_DEFAULTS_CONFIG)
    with _CACHE_LOCK:
        _CACHE_KEY = key
        _CACHE_VALUE = res
    return res


def clear_cache() -> None:
    """Clear the stat-validated in-process cache."""
    global _CACHE_KEY, _CACHE_VALUE
    with _CACHE_LOCK:
        _CACHE_KEY = None
        _CACHE_VALUE = None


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


def agent_default_model(agent: str, *, field: str = "default_model", fallback: str | None = None) -> str | None:
    """Return the configured default model for ``agent``."""
    entry = load_agent_defaults()["agents"].get(agent)
    if not isinstance(entry, dict):
        return fallback
    value = entry.get(field)
    return value if isinstance(value, str) else fallback


def agent_default_effort(agent: str, *, fallback: str | None = None) -> str | None:
    """Return the configured default effort for ``agent``."""
    entry = load_agent_defaults()["agents"].get(agent)
    if not isinstance(entry, dict):
        return fallback
    value = entry.get("default_effort")
    return value if isinstance(value, str) else fallback


def agy_default_model() -> str:
    """Return the effective AGY default model (env override first, else ``agent_defaults.yaml``)."""
    env_val = os.environ.get("LEARN_UK_AGY_MODEL")
    if env_val:
        return env_val
    return str(agent_default_model("agy", fallback="gemini-4-hydrogen-medium"))


def grok_allowed_models() -> frozenset[str]:
    """Return the admitted native Grok model IDs from ``agent_defaults.yaml``."""
    entry = load_agent_defaults()["agents"]["grok"]
    return frozenset(str(m) for m in entry["allowed_models"])


def grok_default_model() -> str:
    """Return the native Grok default model from ``agent_defaults.yaml``."""
    return str(agent_default_model("grok", fallback="grok-4.7"))


def grok_default_effort() -> str:
    """Return the native Grok default effort (env override first, else ``agent_defaults.yaml``)."""
    env_val = os.environ.get("LEARN_UK_GROK_BUILD_EFFORT")
    if env_val:
        return env_val
    return str(agent_default_effort("grok", fallback="high"))


def deepseek_wire_models() -> dict[str, str]:
    """Return bare DeepSeek model ID -> OpenCode provider wire route mapping."""
    entry = load_agent_defaults()["agents"]["deepseek"]
    return {str(k): str(v) for k, v in entry["wire_models"].items()}


def claude_advisor_settings() -> tuple[str, str, str]:
    """Return ``(advisor_model, advised_model, advised_on_request_model)``."""
    cfg = load_agent_defaults()["claude_advisor"]
    return (
        str(cfg["advisor_model"]),
        str(cfg["advised_model"]),
        str(cfg["advised_on_request_model"]),
    )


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


def agy_gemini_model() -> str:
    """Return the ai_llm primary AGY Gemini model."""
    return str(load_agent_defaults()["ai_llm"]["agy_gemini_model"])


def agent_aliases() -> dict[str, str]:
    """Return dispatcher CLI agent alias mapping (e.g. ``sol`` -> ``codex``)."""
    return {str(k): str(v) for k, v in load_agent_defaults()["agent_aliases"].items()}
