"""Telemetry completeness detector over live Monitor API endpoints (AC-04, #3111, #3112).

Detects all three completeness gaps over ``/api/telemetry/v1/process-report`` and
``/api/telemetry/v1/errors?window=7d``:
1. Unknown share of any weekly process measure above its registered overlay threshold.
2. Any weekly process measure with no recorded source or denominator (``result.gaps``).
3. Settled runs without a recorded settlement cause (``settlement_cause_not_recorded``).

Thresholds come from the private runtime overlay (never hardcoded in public ``signals.yaml``).
Missing thresholds, unreachable endpoints, malformed payloads, or stale freshness timestamps
fail closed as ``UNKNOWN`` — never ``CLEAR``.
"""

from __future__ import annotations

import http.client
import math
import os
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from lu_machinery.common import json_depth
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec

MONITOR_BASE_URL_ENV = "LU_SIGNALS_MONITOR_URL"
DEFAULT_MONITOR_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_HTTP_TIMEOUT_S = 10.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_JSON_MAX_DEPTH = 64

UNKNOWN_SHARE_THRESHOLD_KEY = "telemetry.unknown_share_max"
UNRECORDED_CAUSE_THRESHOLD_KEY = "telemetry.unrecorded_settlement_causes_max"

JsonFetcher = Callable[[str, float], Mapping[str, Any]]


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def default_json_fetcher(url: str, timeout_s: float, *, public_view: bool = False) -> Mapping[str, Any]:
    """Fetch a bounded JSON mapping from the local Monitor API over HTTP/HTTPS only."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("monitor URL must be http or https with a hostname")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "signal-loop/1"})
    if public_view:
        # Monitor restricts forwarded requests to the public view even on a direct local connection.
        req.add_header("Forwarded", "for=unknown")
    with opener.open(req, timeout=timeout_s) as resp:
        if getattr(resp, "status", 200) != 200:
            raise ValueError(f"monitor returned HTTP {getattr(resp, 'status', 'unknown')}")
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("monitor response exceeded size bound")
    parsed_json = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(parsed_json, Mapping):
        raise ValueError("monitor response is not a JSON object")
    return parsed_json


def _check_freshness(
    payload: Mapping[str, Any],
    *,
    now: datetime,
    max_age_s: int,
) -> tuple[bool, datetime | None, str | None]:
    """Verify Monitor telemetry payload freshness; stale or missing timestamps fail closed."""
    generated_at = _parse_iso_utc(payload.get("generated_at"))
    freshness = payload.get("freshness")
    if isinstance(freshness, Mapping) and freshness.get("report_stale") is True:
        return False, generated_at, "telemetry_report_stale"
    if generated_at is None:
        return False, None, "telemetry_generated_at_missing"
    age_s = (now - generated_at).total_seconds()
    if age_s > max_age_s or age_s < -300.0:
        return False, generated_at, "telemetry_source_stale"
    return True, generated_at, None


def _missing_metrics(
    spec: SignalSpec, observed_at: datetime, readings: tuple[SignalReading, ...] = (),
) -> DetectorOutput:
    reading = SignalReading("_source", ReadingStatus.UNKNOWN, "telemetry_metrics_missing", observed_at=observed_at)
    return DetectorOutput(
        signal_id=spec.id, readings=(*readings, reading), source_unknown=not readings, unknown_reason=reading.reason_code,
    )


def detect_telemetry_completeness(
    spec: SignalSpec,
    *,
    now: datetime | None = None,
    thresholds: Mapping[str, Any] | None = None,
    monitor_base_url: str | None = None,
    fetcher: JsonFetcher | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> DetectorOutput:
    """Inspect live Monitor telemetry endpoints for completeness gaps."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    max_age_s = spec.freshness.max_age_s if spec.freshness is not None else 900
    cfg_thresholds = thresholds or {}

    if UNKNOWN_SHARE_THRESHOLD_KEY not in cfg_thresholds or UNRECORDED_CAUSE_THRESHOLD_KEY not in cfg_thresholds:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_config",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="threshold_unconfigured",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="threshold_unconfigured",
        )

    unknown_share_max = float(cfg_thresholds[UNKNOWN_SHARE_THRESHOLD_KEY])
    unrecorded_cause_max = float(cfg_thresholds[UNRECORDED_CAUSE_THRESHOLD_KEY])

    base = (monitor_base_url or os.environ.get(MONITOR_BASE_URL_ENV) or DEFAULT_MONITOR_BASE_URL).rstrip("/")
    fetch = fetcher or default_json_fetcher

    try:
        report_payload = fetch(f"{base}/api/telemetry/v1/process-report", timeout_s)
        errors_payload = fetch(f"{base}/api/telemetry/v1/errors?window=7d", timeout_s)
    except (OSError, http.client.HTTPException, urllib.error.URLError, ValueError, KeyError):
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="monitor_telemetry_unreachable",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="monitor_telemetry_unreachable",
        )

    report_fresh, report_ts, report_stale_reason = _check_freshness(report_payload, now=current, max_age_s=max_age_s)
    if not report_fresh:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code=report_stale_reason or "telemetry_source_stale",
                    observed_at=report_ts or current,
                ),
            ),
            source_unknown=True,
            unknown_reason=report_stale_reason or "telemetry_source_stale",
        )

    errors_fresh, errors_ts, errors_stale_reason = _check_freshness(errors_payload, now=current, max_age_s=max_age_s)
    if not errors_fresh:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code=errors_stale_reason or "telemetry_source_stale",
                    observed_at=errors_ts or current,
                ),
            ),
            source_unknown=True,
            unknown_reason=errors_stale_reason or "telemetry_source_stale",
        )

    report_result = report_payload.get("result")
    errors_result = errors_payload.get("result")
    if not isinstance(report_result, Mapping) or not isinstance(errors_result, Mapping):
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="telemetry_payload_malformed",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="telemetry_payload_malformed",
        )

    readings: list[SignalReading] = []

    # 1. Unknown share of any weekly process measure above its registered threshold.
    metrics = report_result.get("metrics")
    if not isinstance(metrics, list):
        return _missing_metrics(spec, current)

    gaps = report_result.get("gaps")
    if gaps is not None and not isinstance(gaps, Mapping):
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="telemetry_payload_malformed",
                    observed_at=report_ts or current,
                ),
            ),
            source_unknown=True,
            unknown_reason="telemetry_payload_malformed",
        )
    gap_keys: set[str] = set()
    if isinstance(gaps, Mapping):
        for gap_metric, gap_reason in sorted(gaps.items()):
            if isinstance(gap_metric, str) and gap_metric.strip() and isinstance(gap_reason, str) and gap_reason.strip():
                gap_keys.add(gap_metric.strip())

    has_measurement = False
    for metric in metrics:
        if not isinstance(metric, Mapping):
            continue
        raw_id = metric.get("id")
        if not isinstance(raw_id, str) or not (metric_id := raw_id.strip()):
            continue
        this_week = metric.get("this_week")
        if not isinstance(this_week, Mapping):
            continue
        unknown_share = this_week.get("unknown_share")
        denominator = this_week.get("denominator")
        withheld_reason = this_week.get("reason")
        # F16: per-measure unavailability (e.g. telemetry_log_missing with null denominator)
        # must emit UNKNOWN for that measure so open unknown-share cases are never falsely cleared.
        if denominator is None and metric_id not in gap_keys and isinstance(withheld_reason, str) and withheld_reason.strip():
            readings.append(
                SignalReading(
                    subject=f"unknown-share:{metric_id}",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="telemetry_measure_unavailable",
                    evidence_ref=f"api:process-report:unavailable:{metric_id}",
                    observed_at=report_ts or current,
                    detail={"metric_id": metric_id, "reason": withheld_reason.strip()},
                )
            )
            continue
        if (
            isinstance(unknown_share, (int, float))
            and not isinstance(unknown_share, bool)
            and not math.isfinite(float(unknown_share))
        ):
            return DetectorOutput(
                signal_id=spec.id,
                readings=(
                    SignalReading(
                        subject="_source",
                        status=ReadingStatus.UNKNOWN,
                        reason_code="telemetry_payload_malformed",
                        observed_at=report_ts or current,
                    ),
                ),
                source_unknown=True,
                unknown_reason="telemetry_payload_malformed",
            )
        if type(denominator) is not int or denominator < 0:
            continue
        if denominator == 0:
            # process_report._block emits a null share for a week with no events.
            if "unknown_share" in this_week and unknown_share is None:
                has_measurement = True
            continue
        if not isinstance(unknown_share, (int, float)) or isinstance(unknown_share, bool):
            continue
        if 0 <= unknown_share <= 1:
            has_measurement = True
        if unknown_share > unknown_share_max:
            readings.append(
                SignalReading(
                    subject=f"unknown-share:{metric_id}",
                    status=ReadingStatus.BREACHED,
                    reason_code="telemetry_unknown_share_high",
                    evidence_ref=f"api:process-report:{metric_id}",
                    observed_at=report_ts or current,
                    metric_name=f"unknown_share:{metric_id}",
                    metric_value=float(unknown_share),
                    detail={
                        "metric_id": metric_id,
                        "unknown_share": float(unknown_share),
                        "unknown": this_week.get("unknown"),
                        "denominator": denominator,
                    },
                )
            )

    # 2. Any weekly process measure with no recorded source or denominator.
    if isinstance(gaps, Mapping):
        for gap_metric, gap_reason in sorted(gaps.items()):
            if isinstance(gap_metric, str) and gap_metric.strip() and isinstance(gap_reason, str) and gap_reason.strip():
                clean_gap = gap_metric.strip()
                readings.append(
                    SignalReading(
                        subject=f"missing-source:{clean_gap}",
                        status=ReadingStatus.BREACHED,
                        reason_code="telemetry_measure_missing_source",
                        evidence_ref=f"api:process-report:gap:{clean_gap}",
                        observed_at=report_ts or current,
                        metric_name=f"missing_source:{clean_gap}",
                        metric_value=1.0,
                        detail={"metric_id": clean_gap, "gap_reason": gap_reason.strip()},
                    )
                )

    # 3. Settled runs without a recorded settlement cause.
    unknown_by_reason = errors_result.get("unknown_by_reason")
    if not isinstance(unknown_by_reason, Mapping):
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="telemetry_errors_malformed",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="telemetry_errors_malformed",
        )
    unrecorded_raw = unknown_by_reason.get("settlement_cause_not_recorded", 0)
    if isinstance(unrecorded_raw, bool) or not isinstance(unrecorded_raw, int):
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="telemetry_errors_malformed",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="telemetry_errors_malformed",
        )
    if unrecorded_raw > unrecorded_cause_max:
        readings.append(
            SignalReading(
                subject="settlement-cause-unrecorded",
                status=ReadingStatus.BREACHED,
                reason_code="telemetry_settlement_cause_unrecorded",
                evidence_ref="api:telemetry-errors:settlement_cause_not_recorded",
                observed_at=errors_ts or current,
                metric_name="settlement_cause_not_recorded",
                metric_value=float(unrecorded_raw),
                detail={"count": unrecorded_raw},
            )
        )

    # Keep explicit gaps and settlement breaches actionable even without measurements.
    if not has_measurement and (not readings or any(r.status is ReadingStatus.BREACHED for r in readings)):
        return _missing_metrics(spec, report_ts or current, tuple(readings))
    if not readings:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_all",
                    status=ReadingStatus.CLEAR,
                    reason_code="telemetry_complete",
                    observed_at=report_ts or current,
                ),
            ),
        )
    return DetectorOutput(signal_id=spec.id, readings=tuple(readings))
