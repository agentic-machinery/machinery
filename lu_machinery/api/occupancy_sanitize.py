"""Shared occupancy occupant sanitizers (no host probes)."""

from __future__ import annotations

import re
from typing import Any

OCCUPANT_KINDS = frozenset({"driver", "worker", "job", "service"})
_OPAQUE_HOST_ID = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_TASK_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_IPV6 = re.compile(r":")
_FQDN = re.compile(r"\.[A-Za-z]{2,}(?:[^A-Za-z0-9]|$)")
_ALIAS_TOKEN = re.compile(
    r"(?:^|[^A-Za-z0-9])(atlas-runner|hramatka|vps)(?:[^A-Za-z0-9]|$)",
    re.IGNORECASE,
)
_HOST_TRAIL_CHARS = ".-_!?;,)'\""
_CANONICAL_ALIASES = frozenset({"atlas-runner", "hramatka", "vps"})
# Retired batch-host roles: never a legitimate opaque glance id again, even if
# an operator's MONITOR_OCCUPANCY_HOST_IDS mapping still points a canonical
# alias at one. A mapping must not resurrect a retired id — it is dropped at
# parse time (see occupancy.parse_host_id_map), same as any other invalid
# opaque id.
RETIRED_HOST_IDS = frozenset({"host-job"})


def _looks_like_host(text: str) -> bool:
    if _IPV4.search(text) or _IPV6.search(text) or _FQDN.search(text):
        return True
    trimmed = text.rstrip(_HOST_TRAIL_CHARS)
    return bool(trimmed and trimmed != text and _FQDN.search(trimmed))


def opaque_host_id(value: str) -> bool:
    return bool(
        _OPAQUE_HOST_ID.fullmatch(value)
        and value not in _CANONICAL_ALIASES
        and value not in RETIRED_HOST_IDS
        and not _IPV4.search(value)
        and not _IPV6.search(value)
        and "." not in value
    )


def safe_field(value: Any, *, role: str = "agent") -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or "/" in text or "\\" in text:
        return None
    if _looks_like_host(text):
        return None
    token = _TASK_TOKEN if role == "task_id" else _SAFE_TOKEN
    if not token.fullmatch(text):
        return None
    if role != "epic" and _ALIAS_TOKEN.search(text):
        return None
    return text


def producer_identity(value: Any) -> str | None:
    """An exact opaque producer token, with no coercion or normalization."""
    if not isinstance(value, str) or safe_field(value, role="task_id") != value:
        return None
    return value


def occupant(
    *,
    kind: str,
    agent: Any = None,
    task_id: Any = None,
    epic: Any = None,
    instance_id: Any = None,
    session_id: Any = None,
) -> dict[str, str | None] | None:
    if kind not in OCCUPANT_KINDS:
        return None
    task = safe_field(task_id, role="task_id")
    if task is None:
        return None
    row: dict[str, str | None] = {
        "kind": kind,
        "agent": safe_field(agent, role="agent"),
        "task_id": task,
        "epic": safe_field(epic, role="epic"),
    }
    if instance_id is not None:
        instance = safe_field(instance_id, role="task_id")
        if instance is None:
            return None
        row["instance_id"] = instance
    if session_id is not None:
        session = producer_identity(session_id)
        if session is not None:
            row["session_id"] = session
    return row
