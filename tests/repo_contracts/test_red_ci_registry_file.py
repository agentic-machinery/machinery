"""Tests for the checked-in red-CI known-failures registry file (P11)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import yaml

from lu_machinery.common.repo_root import machinery_path

REGISTRY_PATH = (
    machinery_path("config/red-ci-known-failures.yaml")
)
MAX_REVIEW_HORIZON_DAYS = 30


def _parse_iso_instant(value: Any) -> datetime:
    """Parse a YAML/JSON timestamp string or a pre-parsed datetime into a UTC instant."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _load_registry_data() -> dict[str, Any]:
    """Load raw registry data for horizon checks."""
    with REGISTRY_PATH.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def test_registry_entries_expire_within_30_days() -> None:
    """Operator decision: review_by must be within 30 days of added_at and reviewed_at.

    Forward guard-rail: the shipped registry has ``entries: []``, so the in-loop
    assertions activate once a real entry lands.
    """
    data = _load_registry_data()
    horizon = timedelta(days=MAX_REVIEW_HORIZON_DAYS)
    for entry in data.get("entries", []):
        governance = entry["governance"]
        added_at = _parse_iso_instant(governance["added_at"])
        reviewed_at = _parse_iso_instant(governance["reviewed_at"])
        review_by = _parse_iso_instant(governance["review_by"])

        assert review_by <= added_at + horizon, (
            f"Entry '{entry['id']}': review_by {review_by.isoformat()} is more than "
            f"{MAX_REVIEW_HORIZON_DAYS} days after added_at {added_at.isoformat()}"
        )
        assert review_by <= reviewed_at + horizon, (
            f"Entry '{entry['id']}': review_by {review_by.isoformat()} is more than "
            f"{MAX_REVIEW_HORIZON_DAYS} days after reviewed_at {reviewed_at.isoformat()}"
        )
