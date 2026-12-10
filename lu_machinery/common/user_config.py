"""The user's private machinery configuration directory, the one resolver every reader uses (#2405).

Per-user configuration (account bindings, pool and admission settings, scanner needles, the CTO
safe-mode file and so on) lives in ``machinery`` under the user config root: ``$XDG_CONFIG_HOME``
when it is an absolute path, else ``$HOME/.config`` (relative values are ignored, as the XDG base
directory specification requires).

For one release the old directory name, ``learn-ukrainian``, is a read fallback, decided per entry:

* an entry that exists in the new directory wins, even a dangling link or one that cannot be read,
  so the reader fails on it instead of silently using the old copy;
* otherwise an entry that exists in the old directory is read from there;
* otherwise the new location is returned, so a file created from it lands in the new directory.

Only "no such file" counts as absent. Any other error while checking an entry (a directory that
cannot be searched, for example) counts as present, so the reader meets that error instead of
taking the other copy or treating the file as missing.

The module uses the standard library only: isolated file-path callers load it with ``runpy``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

CONFIG_DIR_NAME = "machinery"
LEGACY_CONFIG_DIR_NAME = "learn-ukrainian"  # read fallback for one release (#2405)


def config_root(environ: Mapping[str, str] | None = None) -> Path:
    """``$XDG_CONFIG_HOME`` if absolute, else ``$HOME/.config`` (``HOME`` from ``environ`` if absolute)."""
    env = os.environ if environ is None else environ
    base = env.get("XDG_CONFIG_HOME", "")
    if base and os.path.isabs(base):
        return Path(base)
    home = env.get("HOME", "")
    if home and os.path.isabs(home):
        return Path(home) / ".config"
    return Path.home() / ".config"


def config_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The machinery user config directory, where new files belong."""
    return config_root(environ) / CONFIG_DIR_NAME


def absent(path: Path) -> bool:
    """Whether ``path`` is absent: only "no such file" counts. Any other lookup error means present, so the
    reader meets that error instead of switching copies or treating its configuration as missing."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return False


def config_path(name: str, environ: Mapping[str, str] | None = None) -> Path:
    """The location to read ``name`` (a relative path) from, with the one-release fallback above."""
    root = config_root(environ)
    current = root / CONFIG_DIR_NAME / name
    legacy = root / LEGACY_CONFIG_DIR_NAME / name
    if absent(current) and not absent(legacy):
        return legacy
    return current


def moved_entry(path: Path, name: str, environ: Mapping[str, str] | None = None) -> Path | None:
    """The new entry of ``name`` when ``path`` is its old entry and that entry has just gone, else ``None``.

    A host move puts each entry in the new directory and then removes the old one. A reader that
    resolved the old entry just before the removal finds nothing there; a reader whose missing file means "off"
    (scanner needles, the CTO safe mode, model pauses and role bans) reads this entry instead of
    treating its configuration as absent.
    """
    root = config_root(environ)
    if path != root / LEGACY_CONFIG_DIR_NAME / name or not absent(path):
        return None
    current = root / CONFIG_DIR_NAME / name
    return None if absent(current) else current


def config_file(environ: Mapping[str, str] | None, override: str, name: str) -> Path | None:
    """``override`` if set in the environment (empty means none), else :func:`config_path` of ``name``."""
    env = os.environ if environ is None else environ
    if override in env:
        value = env[override]
        return Path(value) if value else None
    return config_path(name, env)
