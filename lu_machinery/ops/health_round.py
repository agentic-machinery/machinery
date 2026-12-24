"""List the warnings and failure groups that nobody has decided, for the daily process report (#2897)."""

from __future__ import annotations

import http.client
import re
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from lu_machinery.common import github_client, json_depth
from lu_machinery.config_layer import load_config
from lu_machinery.signals.detectors.telemetry import DEFAULT_MONITOR_BASE_URL, default_json_fetcher

# Waiting for a place, a shift change and cancelled work are no faults (rule 6 of the card).
_NO_FAULT = re.compile(r"admission:|run:cancelled$|ci:cancelled$|run:orchestrator_handoff$")
_READ_ERRORS = (
    OSError,
    subprocess.SubprocessError,
    http.client.HTTPException,
    sqlite3.Error,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)
# A decision is a table row of the card: `key` first, then the decision, the owner and an ISO date last.
_ROW = re.compile(r"^\|\s*`([A-Za-z][A-Za-z0-9_:]*)`.*\|\s*([^|]+?)\s*\|\s*(\d{4}-\d\d-\d\d)\s*\|\s*$", re.MULTILINE)


def _card_body(card: str, timeout_s: float) -> str:
    repository, _, number = card.partition("#")
    done = github_client.run(
        ["gh", "api", "-X", "GET", f"repos/{repository}/issues/{number}"],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout_s,
    )
    return str(json_depth.loads(done.stdout, max_depth=64)["body"])  # not-a-parameter: nesting bound of the parser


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
        (key, f"warning since {began:%d %b %H:%M} UTC", now - began > timedelta(days=1))  # not-a-parameter: one day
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
    card_body: Callable[[str, float], str] = _card_body,
) -> str:
    """The section's text. A source that cannot be read is named: silence never means that all is decided."""
    now = now or datetime.now(UTC)
    source = "the settings"
    try:
        settings = load_config("health_round.yaml").data
        card, timeout_s, max_lines = settings["card"], settings["timeout_s"], settings["max_lines"]
        source = "the warnings"
        answer = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/ops/v1/alerts", timeout_s)
        if answer.get("status") != "ok":
            raise ValueError("alerts not ok")
        source = "the failed runs"
        errors = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/telemetry/v1/errors?hours=24", timeout_s)["result"]
        failures = errors["failures_by_code"]
        source = "the decisions on the card"
        lines = due(answer["alerts"], failures, decisions(card_body(card, timeout_s)), now)
    except _READ_ERRORS as exc:
        return f"Decisions due: UNKNOWN, {source} could not be read ({type(exc).__name__})."
    if not lines:
        return f"Decisions due: none. Every warning and failure group has a decision in {card}."
    more = [f"- and {len(lines) - max_lines} more"] if len(lines) > max_lines else []
    return "\n".join([f"Decisions due: {len(lines)}. Write each into the table of {card}.", *lines[:max_lines], *more])
