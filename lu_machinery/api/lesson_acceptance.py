"""Accepted lessons per track, from the report KubeDojo's own local service builds from its review records.

The snapshot collector reads it; a page request never does. Nothing here judges a lesson: a report that
cannot be read in full gives a reason and no number.
"""

from __future__ import annotations

import http.client
import re
from datetime import UTC, datetime
from typing import Any

from lu_machinery.common import json_depth

from .monitor_context import MonitorContext
from .panel_values import mapping
from .state_helpers import cache_get_or_compute, cache_get_stored, ctx_scoped_ttl_key

PROJECT_KEY = "kube-dojo"
REFRESH_SECONDS = 300.0
FRESHNESS_BOUND_SECONDS = 420.0
LOCALE = "en"
_HOST, _PORT, _PATH = "127.0.0.1", 8768, "/api/content/coverage"
_SCHEMA = "kubedojo.content_coverage.v1"
_TIMEOUT_S = 10.0
_MAX_BYTES = 16 << 20  # The report lists every page; it is 3 MB for 1,655 pages.
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}", re.ASCII)


def _fetch() -> bytes | None:
    connection = http.client.HTTPConnection(_HOST, _PORT, timeout=_TIMEOUT_S)
    try:
        connection.request("GET", _PATH, headers={"Accept": "application/json"})
        response = connection.getresponse()
        return response.read(_MAX_BYTES + 1) if response.status == 200 else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _tracks(report: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Every track of the taught language, or None when any of them cannot be read."""
    rows = []
    for name, row in mapping(mapping(report.get("tracks")).get(LOCALE)).items():
        accepted, total = _count(mapping(row).get("acceptance_recorded")), _count(mapping(row).get("total"))
        if not _NAME.fullmatch(name) or accepted is None or total is None or accepted > total:
            return None
        rows.append({"track": name, "accepted": accepted, "total": total})
    return rows or None


def collect() -> dict[str, Any]:
    """One reading of the report: ``value`` with the totals per track, or None with a ``reason``."""
    reading: dict[str, Any] = {"observed_at": datetime.now(UTC).isoformat(), "value": None, "reason": None}
    body = _fetch()
    if body is None:
        return {**reading, "reason": "lesson_report_unreachable"}
    try:
        report = mapping(json_depth.loads(body, max_depth=32)) if len(body) <= _MAX_BYTES else {}
    except (ValueError, RecursionError):
        report = {}
    if report.get("coverage_health") == "unknown":
        return {**reading, "reason": "lesson_report_incomplete"}
    parked = report.get("parked_locales")
    tracks = _tracks(report)
    if (report.get("schema") != _SCHEMA or report.get("coverage_health") != "known" or tracks is None
            or not isinstance(parked, list) or not all(isinstance(item, str) and _NAME.fullmatch(item) for item in parked)):
        return {**reading, "reason": "lesson_report_unreadable"}
    return {**reading, "value": {
        "locale": LOCALE, "accepted": sum(row["accepted"] for row in tracks), "total": sum(row["total"] for row in tracks),
        "tracks": tracks, "parked_locales": parked,
    }}


def _key(ctx: MonitorContext) -> str:
    return ctx_scoped_ttl_key(ctx, "lesson_acceptance")


def stored(ctx: MonitorContext) -> dict[str, Any]:
    """The stored reading, empty before the first one; cache-only."""
    entry = cache_get_stored(_key(ctx))
    return mapping(entry[0]) if entry is not None else {}


def refresh_if_due(ctx: MonitorContext) -> None:
    """Read the report again once the stored one is due, or at once after a failed read."""
    entry = cache_get_stored(_key(ctx))
    if entry is None or entry[1] >= REFRESH_SECONDS or mapping(entry[0]).get("value") is None:
        cache_get_or_compute(_key(ctx), REFRESH_SECONDS, collect, force=True)
