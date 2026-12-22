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
from lu_machinery.config_layer import load_config_data

from .monitor_context import MonitorContext
from .panel_values import mapping
from .state_helpers import cache_get_or_compute, cache_get_stored, ctx_scoped_ttl_key

PROJECT_KEY = "kube-dojo"
LOCALE = "en"
_HOST = "127.0.0.1"  # not-a-parameter: the report is only ever read from this machine
_PATH = "/api/content/coverage"
_SCHEMA = "kubedojo.content_coverage.v1"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}", re.ASCII)


def settings() -> dict[str, Any]:
    """The report's port, schedule and limits, from ``monitor_schedule.yaml``."""
    return mapping(load_config_data("monitor_schedule.yaml")["lesson_report"])


def _fetch() -> bytes | None:
    source = settings()
    connection = http.client.HTTPConnection(_HOST, source["port"], timeout=source["timeout_s"])
    try:
        connection.request("GET", _PATH, headers={"Accept": "application/json"})
        response = connection.getresponse()
        return response.read(source["max_bytes"] + 1) if response.status == 200 else None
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
        report = mapping(json_depth.loads(body, max_depth=json_depth.MAX_DEPTH_CEILING)) if len(body) <= settings()["max_bytes"] else {}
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
    entry, refresh_s = cache_get_stored(_key(ctx)), settings()["refresh_s"]
    if entry is None or entry[1] >= refresh_s or mapping(entry[0]).get("value") is None:
        cache_get_or_compute(_key(ctx), refresh_s, collect, force=True)
