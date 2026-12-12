"""CTO seat safe mode: refuse new write dispatches and landing from the CTO seat.

The CTO supervisor writes the safe-mode file (:func:`safe_mode_file`) after two consecutive fast deaths
of the CTO seat and clears it only with its own clear command. While the file exists:

* a new write dispatch whose caller is the CTO seat is refused (read-only dispatches still run);
* the publisher's ``pr-merge`` (enqueue) from the CTO seat is refused.

Dispatched workers are never the CTO seat, so their own chains (dispatch and landing) keep running.
A file that exists but cannot be read or validated refuses with its own reason (fail closed); only a
missing file means "not in safe mode". The file is read fresh on every call, so a subprocess of the
CTO session sees the same state as the session itself.

The CTO seat is identified by the launcher's environment: ``start-claude-cto.sh`` exports
``SESSION_SEAT=cto`` and every epics-lane driver exports ``SESSION_EPIC=epics``. A dispatched worker's
environment is an allowlist (``dispatcher.environment.child_env``) that carries neither, and it always
carries ``LEARN_UKRAINIAN_DISPATCH_TASK_ID``; a process inside a write boundary carries the broker
variable. Either marker makes the caller a worker, never the CTO seat, whatever ``--initiator`` it
passes (workers do copy the CTO's ``--initiator claude-cto``). Outside a worker, a dispatch that names
the CTO seat with ``--initiator claude-cto`` (or a session id ``claude-cto-<id>``) is the CTO seat.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from lu_machinery import config
from lu_machinery.common import json_depth, user_config
from lu_machinery.common.safe_open import safe_open_below

CTO_SEAT = "claude-cto"
_WORKER_MARKERS = ("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER")
_FIELDS = {"set_at": str, "reason": str, "generation": int, "outage_id": str}
_MAX_BYTES = 64 * 1024
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class SafeModeError(ValueError):
    """The safe-mode file exists but cannot be read or validated."""


def safe_mode_file() -> Path:
    """Resolve the default in the home's user config directory or expand an explicit location.

    The user config directory is the one under the home directory, never ``$XDG_CONFIG_HOME``: a process
    with a private config root must still see the seat's safe mode. A home that cannot be resolved, or one
    that is not an absolute path, raises ``SafeModeError``: the state is unknown, never absent.
    """
    value = config.CTO_SAFE_MODE_FILE
    if os.path.isabs(value):
        return Path(value)
    if not value.startswith("~/"):
        raise SafeModeError("location is not an absolute path")
    # Python expands an empty HOME to "/" and a relative one to a relative path; neither is the seat's home.
    if "HOME" in os.environ and not os.path.isabs(os.environ["HOME"]):
        raise SafeModeError("location cannot be resolved (HOME is empty or not absolute)")
    try:
        home = Path.home()
    except (RuntimeError, KeyError):
        raise SafeModeError("location cannot be resolved (no home directory)") from None
    if not home.is_absolute():
        raise SafeModeError("location cannot be resolved (HOME is empty or not absolute)")
    if value == config.CTO_SAFE_MODE_DEFAULT:
        return user_config.config_path(config.CTO_SAFE_MODE_ENTRY, {"HOME": str(home)})
    return home / value[2:]


def _moved(path: Path) -> Path | None:
    """The new entry when ``path`` is the old one and a host move has just renamed it (user_config)."""
    if config.CTO_SAFE_MODE_FILE != config.CTO_SAFE_MODE_DEFAULT:
        return None
    try:
        home = Path.home()
    except (RuntimeError, KeyError):
        return None
    return user_config.moved_entry(path, config.CTO_SAFE_MODE_ENTRY, {"HOME": str(home)})


def _shown(path: Path | None) -> str:
    """The safe-mode location for a message, with the home directory written as ``~``."""
    if path is None:
        return config.CTO_SAFE_MODE_FILE
    try:
        return f"~/{path.relative_to(Path.home())}"
    except (ValueError, RuntimeError, KeyError):
        return str(path)


def is_worker(environment: Mapping[str, str]) -> bool:
    """True when the environment carries a dispatched worker's or a write boundary's marker."""
    return any(environment.get(marker) for marker in _WORKER_MARKERS)


def is_cto_caller(environment: Mapping[str, str], initiator: str | None = None) -> bool:
    """True when the caller is the CTO seat, by explicit initiator or by its launcher environment."""
    if is_worker(environment):
        return False
    name = " ".join(str(initiator or "").split())
    if name == CTO_SEAT or name.startswith(f"{CTO_SEAT}-"):
        return True
    return environment.get("SESSION_SEAT") == "cto" or environment.get("SESSION_EPIC") == "epics"


def _read_bounded(path: Path) -> bytes:
    """At most ``_MAX_BYTES + 1`` bytes of a regular file we own, opened without following or blocking.

    Only a missing parent directory or a missing entry raises ``FileNotFoundError``.
    """
    # O_PATH needs only search permission on the directory, as a plain lookup of the file would.
    directory = os.open(path.parent, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fd = safe_open_below(directory, path.name, os.O_RDONLY)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(_MAX_BYTES + 1)


def read_state(path: Path | None = None) -> dict | None:
    """``None`` when the file is absent; the validated record when present; ``SafeModeError`` otherwise."""
    return _read_state(safe_mode_file() if path is None else path, follow_move=path is None)


def _read_state(path: Path, *, follow_move: bool) -> dict | None:
    try:
        raw = _read_bounded(path)
    except FileNotFoundError:
        moved = _moved(path) if follow_move else None
        return None if moved is None else read_state(moved)
    except OSError as exc:
        # A symlink (dangling or not), FIFO, directory or foreign-owned entry is present but no state record.
        raise SafeModeError(f"cannot be read ({type(exc).__name__})") from None
    if len(raw) > _MAX_BYTES:
        raise SafeModeError(f"is larger than {_MAX_BYTES} bytes")
    try:
        data = json_depth.loads(raw.decode("utf-8"), max_depth=8)
    except (UnicodeError, ValueError, RecursionError):
        raise SafeModeError("is not a JSON object") from None
    if not isinstance(data, dict):
        raise SafeModeError("is not a JSON object")
    for key, kind in _FIELDS.items():
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, kind) or (isinstance(value, str) and not value.strip()):
            raise SafeModeError(f"has no valid {key}")
    return data


def _clean(value: object) -> str:
    return _UNPRINTABLE.sub(" ", str(value))[:200]


def refusal(action: str, environment: Mapping[str, str], initiator: str | None = None) -> str | None:
    """The typed refusal for ``action`` by the CTO seat while in safe mode, else ``None``."""
    if not is_cto_caller(environment, initiator):
        return None
    path: Path | None = None
    try:
        path = safe_mode_file()
        state = _read_state(path, follow_move=True)
    except SafeModeError as exc:
        return (f"CTO_SAFE_MODE_UNREADABLE: {action} refused for the CTO seat: the safe-mode file "
                f"{_shown(path)} {exc}; refusing until the supervisor rewrites or clears it")
    if state is None:
        return None
    return (f"CTO_SAFE_MODE: {action} refused for the CTO seat while {_shown(path)} exists "
            f"(reason: {_clean(state['reason'])}; outage {_clean(state['outage_id'])}, generation "
            f"{state['generation']}, set at {_clean(state['set_at'])}); dispatched workers are unaffected; "
            "only the supervisor's clear command ends safe mode")
