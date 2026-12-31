"""Keep GoatCounter visitor days and export only the cached aggregates."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from datetime import date
from hashlib import sha256
from http.client import HTTPException
from time import monotonic
from typing import NamedTuple, TypeGuard, cast
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric

from lu_machinery.common import json_depth

from .state_helpers import cache_get_stored, schedule_cache_refresh

logger = logging.getLogger(__name__)

_REFRESH_SECONDS = 60
_MAX_RATE_LIMIT_DELAY_SECONDS = 3600
_TIMEOUT_SECONDS = 2
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_JSON_DEPTH = 8
_ERROR_REASONS = ("rate_limited", "upstream", "missing_data")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _count(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= 2**63 - 1


type _Daily = tuple[tuple[str, int], ...]


def _visitor_days(stats: object) -> _Daily | None:
    """Keep only an unambiguous series, with the source's dates and gaps."""
    if not isinstance(stats, list) or not stats:
        return None
    days: dict[str, int] = {}
    for row in stats:
        if not isinstance(row, dict):
            return None
        day, daily = row.get("day"), row.get("daily")
        if not isinstance(day, str) or day in days or not _count(daily):
            return None
        try:
            if date.fromisoformat(day).isoformat() != day:
                return None
        except ValueError:
            return None
        days[day] = daily
    return tuple(days.items())


class _Counts(NamedTuple):
    total: int
    total_events: int
    daily: _Daily | None


class _Observation(NamedTuple):
    counts: _Counts | None
    next_fetch: float
    errors: dict[str, int]
    last_success_at: float | None = None
    last_error: str | None = None

    def current_counts(self, now: float) -> _Counts | None:
        return self.counts if now < self.next_fetch else None

    def failed(self, reason: str, next_fetch: float) -> _Observation:
        errors = self.errors.copy()
        errors[reason] += 1
        return _Observation(None, next_fetch, errors, self.last_success_at, reason)


class GoatCounterCollector:
    """Keep one observation and count failed requests by a fixed reason."""

    def __init__(self, site: str, token: str) -> None:
        self._request = Request(
            f"{site}/api/v0/stats/total",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        # Snapshot collection constructs a new collector every tick. Share its
        # in-flight request and result only for the same site and credentials.
        self._key = "goatcounter:" + sha256((site + "\0" + token).encode()).hexdigest()

    @classmethod
    def from_env(cls) -> GoatCounterCollector | None:
        site = os.getenv("LU_GOATCOUNTER_SITE_URL", "").strip()
        token = os.getenv("LU_GOATCOUNTER_API_TOKEN", "").strip()
        if not site and not token:
            return None
        try:
            url = urlsplit(site)
            port = url.port
        except ValueError:
            logger.warning("GoatCounter exporter disabled because the site URL is invalid")
            return None
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or any(char.isspace() for char in url.netloc)
            or port == 0
        ):
            logger.warning("GoatCounter exporter disabled because an HTTPS site origin is required")
            return None
        if not token or any(not "!" <= char <= "~" for char in token):
            logger.warning("GoatCounter exporter disabled because the API token is missing or invalid")
            return None
        return cls(f"https://{url.netloc}", token)

    def _observation(self) -> _Observation:
        stored = cache_get_stored(self._key)
        if stored is None:
            return _Observation(None, 0.0, dict.fromkeys(_ERROR_REASONS, 0))
        return cast(_Observation, stored[0])

    def _refresh(self) -> _Observation:
        previous = self._observation()
        started = monotonic()
        next_fetch = started + _REFRESH_SECONDS
        try:
            with self._opener.open(self._request, timeout=_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    return previous.failed("upstream", next_fetch)
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            with exc:
                if exc.code == 429:
                    reset = exc.headers.get("X-Rate-Limit-Reset", "").strip()
                    if reset.isascii() and reset.isdecimal() and len(reset) <= 9:
                        delay = min(int(reset), _MAX_RATE_LIMIT_DELAY_SECONDS)
                        next_fetch = max(next_fetch, monotonic() + delay)
                    return previous.failed("rate_limited", next_fetch)
            return previous.failed("upstream", next_fetch)
        except (HTTPException, OSError, ValueError):
            return previous.failed("upstream", next_fetch)

        try:
            payload = json_depth.loads(body, max_depth=_MAX_JSON_DEPTH) if len(body) <= _MAX_RESPONSE_BYTES else None
        except (ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict) and _count(payload.get("total")) and _count(payload.get("total_events")):
            counts = _Counts(payload["total"], payload["total_events"], _visitor_days(payload.get("stats")))
            return _Observation(counts, next_fetch, previous.errors, started)
        return previous.failed("missing_data", next_fetch)

    def collect(self) -> Iterator[Metric]:
        observation = self._observation()
        now = monotonic()
        counts = observation.current_counts(now)
        if now >= observation.next_fetch:
            schedule_cache_refresh(
                self._key,
                _REFRESH_SECONDS,
                self._refresh,
                should_refresh=lambda: monotonic() >= self._observation().next_fetch,
            )

        yield GaugeMetricFamily(
            "lu_goatcounter_collection_success",
            "Whether the exporter has current GoatCounter counts.",
            value=int(counts is not None),
        )
        if observation.last_success_at is not None:
            yield GaugeMetricFamily(
                "lu_goatcounter_snapshot_age_seconds",
                "Age of the last successful GoatCounter observation at snapshot collection.",
                value=max(0.0, now - observation.last_success_at),
            )
        if observation.last_error is not None:
            last_error = GaugeMetricFamily(
                "lu_goatcounter_last_error",
                "Error reason for the most recent completed GoatCounter collection, if it failed.",
                labels=["reason"],
            )
            last_error.add_metric([observation.last_error], 1)
            yield last_error
        errors = CounterMetricFamily(
            "lu_goatcounter_collection_errors",
            "Failed GoatCounter collection attempts.",
            labels=["reason"],
        )
        for reason, count in observation.errors.items():
            errors.add_metric([reason], count)
        yield errors
        if counts is not None:
            yield GaugeMetricFamily(
                "lu_goatcounter_visitors",
                "Aggregate GoatCounter visitors including events over the default window.",
                value=counts.total,
            )
            yield GaugeMetricFamily(
                "lu_goatcounter_event_visitors",
                "Aggregate GoatCounter event visitors over the default window.",
                value=counts.total_events,
            )
