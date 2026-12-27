"""Measure both dashboard publications independently of weekly metric completeness."""

from __future__ import annotations

import http.client
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from lu_machinery.signals.detectors.telemetry import (
    DEFAULT_HTTP_TIMEOUT_S,
    DEFAULT_MONITOR_BASE_URL,
    MONITOR_BASE_URL_ENV,
    _parse_iso_utc,
    default_json_fetcher,
)
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec
from lu_machinery.telemetry.query import PUBLIC_CALLER, TRUSTED_CALLER, Caller


def _read_report(caller: Caller, url: str, clock: Callable[[], datetime], timeout_s: float, max_age_s: int) -> SignalReading:
    try:
        data = default_json_fetcher(url, timeout_s, public_view=caller is PUBLIC_CALLER)
        published = _parse_iso_utc(data.get("generated_at"))
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        return SignalReading(caller.name, ReadingStatus.BREACHED, "report_unreadable", observed_at=clock())

    now = clock()
    result = data.get("result")
    metrics = result.get("metrics") if isinstance(result, Mapping) else None
    if (
        data.get("scopes") != list(caller.scopes)
        or not isinstance(metrics, list)
        or not any(
            isinstance(row, Mapping)
            and isinstance(row.get("id"), str) and row["id"].strip()
            and isinstance(row.get("this_week"), Mapping) and "denominator" in row["this_week"]
            for row in metrics
        )
    ):
        return SignalReading(caller.name, ReadingStatus.BREACHED, "report_unavailable", observed_at=now)
    # The API marks an in-progress refresh stale after one interval, before the job's stale deadline.
    if published is None or not 0 <= (now - published).total_seconds() <= max_age_s:
        return SignalReading(caller.name, ReadingStatus.BREACHED, "report_stale", observed_at=now)
    return SignalReading(caller.name, ReadingStatus.CLEAR, "report_fresh", observed_at=published)


def detect_monitor_reports(
    spec: SignalSpec,
    *,
    now: datetime | None = None,
    thresholds: Mapping[str, Any] | None = None,
    monitor_base_url: str | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> DetectorOutput:
    """A trusted timeout must not be hidden by a fresh public result, or vice versa."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    started = monotonic()

    def clock() -> datetime:
        # A report can be published during either request. Age it at receipt, on the tick's clock.
        return current + timedelta(seconds=monotonic() - started)

    base = (monitor_base_url or os.environ.get(MONITOR_BASE_URL_ENV) or DEFAULT_MONITOR_BASE_URL).rstrip("/")
    url = f"{base}/api/telemetry/v1/process-report"
    max_age_s = spec.freshness.max_age_s if spec.freshness else -1
    return DetectorOutput(spec.id, tuple(
        _read_report(caller, url, clock, timeout_s, max_age_s) for caller in (TRUSTED_CALLER, PUBLIC_CALLER)
    ))
