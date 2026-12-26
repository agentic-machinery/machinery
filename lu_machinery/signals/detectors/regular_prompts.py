"""Tell the coordinator when a regular prompt is late, its starter is silent or its result was not written down (#3729)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery import regular_prompts
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec
from lu_machinery.state_paths import batch_state_dir

CALENDAR_SIGNAL = "regular-prompts-calendar"
# The reasons of ``regular_prompts.problems``; the coverage check of the signal register reads this list.
WATCHER_OUTCOMES = ("prompt_late", "starter_silent", "result_missing", "history_unreadable")


def detect_regular_prompts(
    spec: SignalSpec, *, now: datetime | None = None, thresholds: Mapping[str, Any] | None = None,
    batch_state: Path | None = None,
) -> DetectorOutput:
    """One case for each late thing. Without a calendar all of them stay open, and ``CALENDAR_SIGNAL`` rings: as a case
    of the same signal it would make the loop close the others."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    whole = spec.id == CALENDAR_SIGNAL
    try:
        found = regular_prompts.problems(batch_state or batch_state_dir(), current)
    except regular_prompts.CalendarError:
        status = ReadingStatus.BREACHED if whole else ReadingStatus.UNKNOWN
        return DetectorOutput(spec.id, (SignalReading("calendar", status, "calendar_unusable", observed_at=current),))
    if whole or not found:
        return DetectorOutput(spec.id, (SignalReading("calendar", ReadingStatus.CLEAR, "prompts_on_time", observed_at=current),))
    return DetectorOutput(spec.id, tuple(
        SignalReading(subject, ReadingStatus.BREACHED, reason, observed_at=current) for subject, reason in found.items()))
