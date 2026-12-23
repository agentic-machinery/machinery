"""List the warnings and failure groups that nobody has decided, for the daily process report (#2897)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from lu_machinery.common import github_client, json_depth
from lu_machinery.signals.detectors.telemetry import DEFAULT_MONITOR_BASE_URL, default_json_fetcher

CARD = "agentic-machinery/machinery#2897"
_TIMEOUT_S = 20.0
_MAX_LINES = 20
# Waiting for a place, a shift change and cancelled work are no faults (rule 6 of the card).
_NO_FAULT = re.compile(r"admission:|run:cancelled$|ci:cancelled$|run:orchestrator_")
# A decision is a table row of the card: `key` first, then the decision, the owner and an ISO date last.
_ROW = re.compile(r"^\|\s*`([A-Za-z][A-Za-z0-9_:]*)`.*\|\s*([^|]+?)\s*\|\s*(\d{4}-\d\d-\d\d)\s*\|\s*$", re.MULTILINE)


def _card_body() -> str:
    repository, _, number = CARD.partition("#")
    done = github_client.run(
        ["gh", "api", "-X", "GET", f"repos/{repository}/issues/{number}"],
        capture_output=True,
        text=True,
        check=True,
        timeout=_TIMEOUT_S,
    )
    return str(json_depth.loads(done.stdout, max_depth=64)["body"])


def decisions(body: str) -> dict[str, tuple[str, date]]:
    """Owner and date of each decided key; a later row of the card replaces an earlier one."""
    return {key: (owner, date.fromisoformat(by)) for key, owner, by in _ROW.findall(body)}


def due(
    alerts: list[Mapping[str, Any]], failures: Mapping[str, int], decided: Mapping[str, tuple[str, date]], now: datetime
) -> list[str]:
    """One line per key that has no decision or whose date has passed, the oldest warning first."""
    since: dict[str, datetime] = {}
    for alert in alerts:
        began = datetime.fromisoformat(str(alert["starts_at"]))
        name = str(alert["alertname"])
        since[name] = min(began, since.get(name, began))
    seen = [
        (key, f"warning since {began:%d %b %H:%M} UTC", now - began > timedelta(days=1))
        for key, began in sorted(since.items(), key=lambda item: item[1])
    ]
    seen += [
        (key, f"{count} in 24 hours", False)
        for key, count in sorted(failures.items(), key=lambda item: -item[1])
        if not _NO_FAULT.match(key)
    ]
    lines = []
    for key, what, old in seen:
        if key not in decided:
            lines.append(f"- {key}: {what}. {'OLDER THAN A DAY, no decision' if old else 'New, no decision'}.")
        elif decided[key][1] < now.date():
            lines.append(f"- {key}: {what}. Its date has passed: {decided[key][1]}, owner {decided[key][0]}.")
    return lines


def section(
    *,
    now: datetime | None = None,
    fetch: Callable[[str, float], Mapping[str, Any]] = default_json_fetcher,
    card: Callable[[], str] = _card_body,
) -> str:
    """The section's text. A source that cannot be read is named: silence never means that all is decided."""
    now = now or datetime.now(UTC)
    try:
        source = "the warnings"
        answer = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/ops/v1/alerts", _TIMEOUT_S)
        if answer.get("status") != "ok":
            raise ValueError("alerts not ok")
        source = "the failed runs"
        failures = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/telemetry/v1/errors?hours=24", _TIMEOUT_S)["result"][
            "failures_by_code"
        ]
        source = "the decisions on the card"
        lines = due(answer["alerts"], failures, decisions(card()), now)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"Decisions due: UNKNOWN, {source} could not be read ({type(exc).__name__})."
    if not lines:
        return f"Decisions due: none. Every warning and failure group has a decision in {CARD}."
    more = [f"- and {len(lines) - _MAX_LINES} more"] if len(lines) > _MAX_LINES else []
    return "\n".join([f"Decisions due: {len(lines)}. Write each into the table of {CARD}.", *lines[:_MAX_LINES], *more])
