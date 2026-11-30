"""Export aggregate GoatCounter statistics from the Monitor snapshot writer."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric

from lu_machinery.common import json_depth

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


class GoatCounterCollector:
    """Keep one observation and count failed requests by a fixed reason."""

    def __init__(self, site: str, token: str) -> None:
        self._request = Request(
            f"{site}/api/v0/stats/total",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self._next_fetch = 0.0
        self._counts: tuple[int, int] | None = None
        self._errors = dict.fromkeys(_ERROR_REASONS, 0)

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

    def _refresh(self) -> None:
        self._counts = None
        self._next_fetch = monotonic() + _REFRESH_SECONDS
        try:
            with self._opener.open(self._request, timeout=_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    self._errors["upstream"] += 1
                    return
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            with exc:
                if exc.code == 429:
                    self._errors["rate_limited"] += 1
                    reset = exc.headers.get("X-Rate-Limit-Reset", "").strip()
                    if reset.isascii() and reset.isdecimal() and len(reset) <= 9:
                        delay = min(int(reset), _MAX_RATE_LIMIT_DELAY_SECONDS)
                        self._next_fetch = max(self._next_fetch, monotonic() + delay)
                else:
                    self._errors["upstream"] += 1
            return
        except HTTPException, OSError, ValueError:
            self._errors["upstream"] += 1
            return

        try:
            payload = json_depth.loads(body, max_depth=_MAX_JSON_DEPTH) if len(body) <= _MAX_RESPONSE_BYTES else None
        except ValueError, RecursionError:
            payload = None
        if isinstance(payload, dict) and all(
            type(payload.get(key)) is int and 0 <= payload[key] <= 2**63 - 1 for key in ("total", "total_events")
        ):
            self._counts = payload["total"], payload["total_events"]
        else:
            self._errors["missing_data"] += 1

    def collect(self) -> Iterator[Metric]:
        if monotonic() >= self._next_fetch:
            self._refresh()

        yield GaugeMetricFamily(
            "lu_goatcounter_collection_success",
            "Whether the last GoatCounter collection succeeded.",
            value=int(self._counts is not None),
        )
        errors = CounterMetricFamily(
            "lu_goatcounter_collection_errors",
            "Failed GoatCounter collection attempts.",
            labels=["reason"],
        )
        for reason, count in self._errors.items():
            errors.add_metric([reason], count)
        yield errors
        if self._counts is not None:
            total, events = self._counts
            yield GaugeMetricFamily(
                "lu_goatcounter_visitors",
                "Aggregate GoatCounter visitors including events over the default window.",
                value=total,
            )
            yield GaugeMetricFamily(
                "lu_goatcounter_event_visitors",
                "Aggregate GoatCounter event visitors over the default window.",
                value=events,
            )
