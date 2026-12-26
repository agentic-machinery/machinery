"""Measure the page list that readers get, independently of collector liveness."""

from __future__ import annotations

import http.client
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from lu_machinery.signals.detectors.telemetry import (
    DEFAULT_HTTP_TIMEOUT_S,
    DEFAULT_MONITOR_BASE_URL,
    MONITOR_BASE_URL_ENV,
    JsonFetcher,
    _parse_iso_utc,
    default_json_fetcher,
)
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec


def detect_monitor_pages(
    spec: SignalSpec,
    *,
    now: datetime | None = None,
    thresholds: Mapping[str, Any] | None = None,
    monitor_base_url: str | None = None,
    fetcher: JsonFetcher | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> DetectorOutput:
    """Only a current, nonempty publication clears a page-list incident."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    base = (monitor_base_url or os.environ.get(MONITOR_BASE_URL_ENV) or DEFAULT_MONITOR_BASE_URL).rstrip("/")
    try:
        data = (fetcher or default_json_fetcher)(f"{base}/api/state/pages/v1", timeout_s)
        collected = _parse_iso_utc(data.get("collected_at"))
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        reading = SignalReading("pages", ReadingStatus.BREACHED, "pages_unreadable", observed_at=current)
    else:
        pages = data.get("pages")
        age = data.get("age_s")
        if (
            data.get("availability") != "ok"
            or not isinstance(pages, list)
            or not any(
                isinstance(row, Mapping)
                and all(isinstance(row.get(key), str) and row[key].strip() for key in ("kind", "slug"))
                for row in pages
            )
        ):
            reading = SignalReading("pages", ReadingStatus.BREACHED, "pages_unavailable", observed_at=current)
        elif (
            data.get("stale") is not False
            or spec.freshness is None
            or isinstance(age, bool)
            or not isinstance(age, (int, float))
            or not 0 <= age <= spec.freshness.max_age_s
            or collected is None
            or not 0 <= (current - collected).total_seconds() <= spec.freshness.max_age_s
        ):
            reading = SignalReading("pages", ReadingStatus.BREACHED, "pages_stale", observed_at=current)
        else:
            reading = SignalReading("pages", ReadingStatus.CLEAR, "pages_fresh", observed_at=collected)
    return DetectorOutput(spec.id, (reading,))
