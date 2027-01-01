"""Process-scoped Git fsync durability settings for isolated Git environments.

Hosts configure ``core.fsync=all`` and ``core.fsyncMethod=batch`` in
``/etc/gitconfig`` so Git commits, fetches, worktrees, and ref updates survive
power loss on XFS and ext4. Programs that disable system configuration
(``GIT_CONFIG_NOSYSTEM`` or ``GIT_CONFIG_SYSTEM``) before writing to persistent
repositories re-inject these two settings at process command scope here, never
into a repository's own config file.
"""

from __future__ import annotations

from collections.abc import Mapping

GIT_DURABILITY_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.fsync", "all"),
    ("core.fsyncMethod", "batch"),
)
_DURABILITY_KEYS: frozenset[str] = frozenset(key.lower() for key, _ in GIT_DURABILITY_CONFIG)


def git_durability_args() -> tuple[str, ...]:
    """Return ``-c key=value`` arguments for command-scope Git durability."""
    return tuple(arg for key, value in GIT_DURABILITY_CONFIG for arg in ("-c", f"{key}={value}"))


def system_config_disabled(env: Mapping[str, str]) -> bool:
    """Return True when ``env`` suppresses or redirects ``/etc/gitconfig``."""
    return "GIT_CONFIG_NOSYSTEM" in env or "GIT_CONFIG_SYSTEM" in env


def _preserved_config_pairs(env: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return valid existing ``GIT_CONFIG_COUNT`` pairs, excluding durability keys."""
    raw_count = env.get("GIT_CONFIG_COUNT")
    if raw_count is None or not raw_count.isascii() or not raw_count.isdecimal():
        return []
    count = int(raw_count)
    pairs: list[tuple[str, str]] = []
    for index in range(count):
        key = env.get(f"GIT_CONFIG_KEY_{index}")
        value = env.get(f"GIT_CONFIG_VALUE_{index}")
        if key is None or value is None:
            return []
        if key.lower() not in _DURABILITY_KEYS:
            pairs.append((key, value))
    return pairs


def apply_git_durability_env(env: dict[str, str]) -> dict[str, str]:
    """Set command-scope durability pairs via ``GIT_CONFIG_COUNT`` in ``env``.

    Preserves any valid existing ``GIT_CONFIG_COUNT`` entries at their original
    leading indices, drops ``GIT_CONFIG_PARAMETERS`` (which Git parses after
    ``GIT_CONFIG_COUNT``), removes stale/malformed ``GIT_CONFIG_KEY_*`` and
    ``GIT_CONFIG_VALUE_*`` variables, and appends ``GIT_DURABILITY_CONFIG`` last.
    """
    pairs = _preserved_config_pairs(env)
    for key in [
        name
        for name in env
        if name in {"GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}
        or name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    ]:
        del env[key]
    pairs.extend(GIT_DURABILITY_CONFIG)
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for index, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def preserve_git_durability_env(env: dict[str, str]) -> dict[str, str]:
    """Re-apply durability settings if ``env`` suppresses system config."""
    if system_config_disabled(env):
        apply_git_durability_env(env)
    return env
