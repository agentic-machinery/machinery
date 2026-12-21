"""Overdue CTO retro decisions detector (AC-04, #2897, Council Astra slice-1 requirement).

Reads structured due decision IDs via ``lu_machinery.retro_ledger`` directly rather than
relying solely on exit code 1 (which can mean either due decisions or a missed retro).
Exit 2 / unreadable ledgers return ``UNKNOWN``, never ``CLEAR``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lu_machinery.common.repo_root import machinery_root
from lu_machinery.retro_ledger import (
    DEFAULT_MAX_RETRO_AGE_DAYS,
    OPEN_STATUSES,
    LedgerUnavailable,
    dated_folders,
    load_ledger,
    validate,
)
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec

RETROS_DIR_ENV = "LU_SIGNALS_RETROS_DIR"


def _default_retros_dir() -> Path:
    override = os.environ.get(RETROS_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return machinery_root().parent / "docs" / "cto" / "retros"


def detect_overdue_decisions(
    spec: SignalSpec,
    *,
    now: datetime | None = None,
    retros_dir: Path | None = None,
    thresholds: Mapping[str, Any] | None = None,
    max_retro_age_days: int | None = None,
) -> DetectorOutput:
    """Detect overdue retro decisions with structured decision IDs and missed-retro separation."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    as_of: date = current.date()
    base = retros_dir if retros_dir is not None else _default_retros_dir()

    age_limit = max_retro_age_days
    if age_limit is None and thresholds and "retro.max_age_days" in thresholds:
        age_limit = int(thresholds["retro.max_age_days"])
    if age_limit is None:
        age_limit = DEFAULT_MAX_RETRO_AGE_DAYS

    code, _lines = validate(base, as_of=as_of, max_retro_age_days=age_limit)
    if code == 2:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="retro_ledger_invalid",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="retro_ledger_invalid",
        )

    try:
        folders, _rejected = dated_folders(base)
    except OSError:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_source",
                    status=ReadingStatus.UNKNOWN,
                    reason_code="retro_dir_unreadable",
                    observed_at=current,
                ),
            ),
            source_unknown=True,
            unknown_reason="retro_dir_unreadable",
        )

    readings: list[SignalReading] = []
    ledger_dates: list[date] = []
    for retro_date, folder in sorted(folders):
        try:
            _schema, rows = load_ledger(folder, retro_date)
        except LedgerUnavailable as exc:
            if exc.reason == "decisions_missing":
                continue
            return DetectorOutput(
                signal_id=spec.id,
                readings=(
                    SignalReading(
                        subject="_source",
                        status=ReadingStatus.UNKNOWN,
                        reason_code="retro_ledger_invalid",
                        observed_at=current,
                    ),
                ),
                source_unknown=True,
                unknown_reason=exc.reason,
            )
        ledger_dates.append(retro_date)
        for row in rows:
            if row["status"] not in OPEN_STATUSES:
                continue
            raw_review_by = row.get("review_by")
            review_by = date.fromisoformat(raw_review_by) if isinstance(raw_review_by, str) else None
            if review_by is None or review_by <= as_of:
                decision_id = str(row["id"])
                readings.append(
                    SignalReading(
                        subject=decision_id,
                        status=ReadingStatus.BREACHED,
                        reason_code="retro_decision_overdue",
                        evidence_ref=f"retro:{retro_date.isoformat()}:{decision_id}",
                        observed_at=current,
                        detail={
                            "decision_id": decision_id,
                            "owner": str(row.get("owner") or spec.owner),
                            "review_by": raw_review_by,
                            "status": str(row["status"]),
                        },
                    )
                )

    newest = max(ledger_dates) if ledger_dates else None
    if newest is None or (as_of - newest).days > age_limit:
        readings.append(
            SignalReading(
                subject="retro-missed",
                status=ReadingStatus.BREACHED,
                reason_code="retro_missed",
                evidence_ref=f"retro:newest:{newest.isoformat() if newest else 'none'}",
                observed_at=current,
                detail={"newest_retro": newest.isoformat() if newest else None, "max_age_days": age_limit},
            )
        )

    if not readings:
        return DetectorOutput(
            signal_id=spec.id,
            readings=(
                SignalReading(
                    subject="_all",
                    status=ReadingStatus.CLEAR,
                    reason_code="no_overdue_decisions",
                    observed_at=current,
                ),
            ),
        )

    return DetectorOutput(signal_id=spec.id, readings=tuple(readings))
