"""Tell the coordinator when a regular prompt is late, its starter is silent or its result was not written down (#3729)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery import regular_prompts
from lu_machinery.signals.types import DetectorOutput, ReadingStatus, SignalReading, SignalSpec
from lu_machinery.state_paths import batch_state_dir

# The reasons of ``regular_prompts.problems``; the coverage check of the signal register reads this list.
WATCHER_OUTCOMES = ("prompt_late", "starter_silent", "result_missing", "history_unreadable")


def detect_regular_prompts(
    spec: SignalSpec, *, now: datetime | None = None, thresholds: Mapping[str, Any] | None = None,
    batch_state: Path | None = None,
) -> DetectorOutput:
    """One case for each late thing; a calendar nobody can read starts nothing, so it is a case and never "fine"."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    root = batch_state or batch_state_dir()
    try:
        found = regular_prompts.problems(root, current)
    except regular_prompts.CalendarError:  # the open cases stay open: nobody can say that they are over
        return DetectorOutput(spec.id, (
            SignalReading("calendar", ReadingStatus.BREACHED, "calendar_unusable", observed_at=current),
            *(SignalReading(name, ReadingStatus.UNKNOWN, "calendar_unusable", observed_at=current) for name in ("starter", "other", *regular_prompts.starter(root)[2]))))
    readings = tuple(SignalReading(subject, ReadingStatus.BREACHED, reason, observed_at=current) for subject, reason in found.items())
    return DetectorOutput(spec.id, readings or (
        SignalReading("_all", ReadingStatus.CLEAR, "prompts_on_time", observed_at=current),))
