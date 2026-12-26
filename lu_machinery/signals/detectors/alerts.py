"""Alert-backed slice-1 detectors (operator CLI sign-out and monitor health) with strict freshness checks."""

from __future__ import annotations

import http.client
import os
import re
import urllib.error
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


def _is_stale(spec: SignalSpec, *, now: datetime, observed_at: datetime) -> bool:
    max_age_s = spec.freshness.max_age_s if spec.freshness is not None else 120
    age_s = (now - observed_at).total_seconds()
    return age_s > max_age_s or age_s < -300.0


def _read_ops_alerts(
    spec: SignalSpec,
    *,
    now: datetime,
    monitor_base_url: str | None = None,
    fetcher: JsonFetcher | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> tuple[list[Mapping[str, Any]] | None, datetime | None, str | None]:
    base = (monitor_base_url or os.environ.get(MONITOR_BASE_URL_ENV) or DEFAULT_MONITOR_BASE_URL).rstrip("/")
    fetch = fetcher or default_json_fetcher
    try:
        payload = fetch(f"{base}/api/ops/v1/alerts", timeout_s)
    except (OSError, http.client.HTTPException, urllib.error.URLError, ValueError):
        return None, None, "monitor_alerts_unreachable"

    if payload.get("status") != "ok":
        reason = str(payload.get("reason_code") or "alerts_status_not_ok")
        return None, None, reason

    observed_at = _parse_iso_utc(payload.get("observed_at"))
    if observed_at is None:
        return None, None, "alerts_observed_at_missing"
    if _is_stale(spec, now=now, observed_at=observed_at):
        return None, observed_at, "alerts_source_stale"

    alerts = payload.get("alerts")
    if not isinstance(alerts, list):
        return None, observed_at, "alerts_payload_malformed"
    rows = [item for item in alerts if isinstance(item, Mapping)]
    return rows, observed_at, None


def detect_monitor_health(
    spec: SignalSpec,
    *,
    now: datetime | None = None,
    thresholds: Mapping[str, Any] | None = None,
    monitor_base_url: str | None = None,
    fetcher: JsonFetcher | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> DetectorOutput:
    """Detect whether the Monitor API health surface is reachable and fresh (parent signal)."""
    _ = thresholds
    current = (now or datetime.now(UTC)).astimezone(UTC)
    base = (monitor_base_url or os.environ.get(MONITOR_BASE_URL_ENV) or DEFAULT_MONITOR_BASE_URL).rstrip("/")
    fetch = fetcher or default_json_fetcher
    try:
        payload = fetch(f"{base}/api/health", timeout_s)
    except (OSError, http.client.HTTPException, urllib.error.URLError, ValueError):
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="monitor-api",
                    status=ReadingStatus.BREACHED,
                    reason_code="monitor_health_unreachable",
                    evidence_ref="api:health:unreachable",
                    observed_at=current,
                ),
            ),
        )
    status = str(payload.get("status") or "").lower()
    if status != "ok":
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="monitor-api",
                    status=ReadingStatus.BREACHED,
                    reason_code="monitor_health_degraded",
                    evidence_ref=f"api:health:{status or 'unknown'}",
                    observed_at=current,
                ),
            ),
        )
    # Legacy health responses omit checked_at. A supplied timestamp must be usable and fresh.
    checked_at: datetime | None = current
    if "checked_at" in payload:
        try:
            checked_at = _parse_iso_utc(payload["checked_at"])
        except OverflowError:  # UTC conversion crossed the representable date range.
            checked_at = None
        if checked_at is None or _is_stale(spec, now=current, observed_at=checked_at):
            reason = "monitor_health_checked_at_invalid" if checked_at is None else "monitor_health_stale"
            reading = SignalReading("_source", ReadingStatus.UNKNOWN, reason, observed_at=checked_at)
            return DetectorOutput(spec.id, (reading,), source_unknown=True, unknown_reason=reason)
    return DetectorOutput(
        signal_id=spec.id,
        readings=(
            SignalReading(
                subject="monitor-api",
                status=ReadingStatus.CLEAR,
                reason_code="monitor_healthy",
                observed_at=checked_at,
            ),
        ),
    )


_SUBJECT_SLUG_RE = re.compile(r"[^a-z0-9._-]+")


def _slugify_cli_subject(raw_subject: object) -> str:
    """Normalize Monitor CLI display labels (e.g. 'Cursor agent') into ledger-safe machine identifiers."""
    if not isinstance(raw_subject, str) or not raw_subject.strip():
        return "cli:unknown"
    slug = _SUBJECT_SLUG_RE.sub("-", raw_subject.strip().lower()).strip("-")
    return f"cli:{slug or 'unknown'}"


def detect_operator_cli_signed_out(
    spec: SignalSpec,
    *,
    now: datetime | None = None,
    thresholds: Mapping[str, Any] | None = None,
    monitor_base_url: str | None = None,
    fetcher: JsonFetcher | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> DetectorOutput:
    """Detect operator-only CLI sign-out alerts (``CliHealthSignedOut``) for immediate owner escalation."""
    _ = thresholds
    current = (now or datetime.now(UTC)).astimezone(UTC)
    alerts, observed_at, err = _read_ops_alerts(
        spec,
        now=current,
        monitor_base_url=monitor_base_url,
        fetcher=fetcher,
        timeout_s=timeout_s,
    )
    if alerts is None:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code=err or "monitor_alerts_unreachable",
                    observed_at=observed_at or current,
                ),
            ),
            source_unknown=True,
            unknown_reason=err or "monitor_alerts_unreachable",
        )

    readings: list[SignalReading] = []
    seen_subjects: set[str] = set()
    for row in alerts:
        if row.get("alertname") != "CliHealthSignedOut":
            continue
        raw_subject = row.get("subject")
        subject = _slugify_cli_subject(raw_subject)
        if subject in seen_subjects:
            continue
        seen_subjects.add(subject)
        readings.append(
            SignalReading(
                subject=subject,
                status=ReadingStatus.BREACHED,
                reason_code="cli_signed_out",
                evidence_ref=f"alert:CliHealthSignedOut:{subject}",
                observed_at=observed_at or current,
                detail={"alertname": "CliHealthSignedOut", "subject": subject},
            )
        )

    if not readings:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_all",
                    status=ReadingStatus.CLEAR,
                    reason_code="all_clis_signed_in",
                    observed_at=observed_at or current,
                ),
            ),
        )
    return DetectorOutput(signal_id=spec.id, readings=tuple(readings))
