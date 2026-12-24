"""List what nobody has decided and which readings got worse, for the daily process report (#2897)."""

from __future__ import annotations

import http.client
import math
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


def _prometheus(query: str) -> list[dict[str, Any]]:
    from lu_machinery.api.ops_router import _prometheus_vector  # lazy-ok: loads the Monitor's routes

    return _prometheus_vector(query)


def worse(
    settings: Mapping[str, Any], decided: Mapping[str, tuple[str, date]], query: Callable[[str], list[dict[str, Any]]]
) -> list[str]:
    """One line per watched reading that is clearly above the week or the 30 days before, or that has no value."""
    lines = []
    for name, reading in settings["readings"].items():
        values = []
        for window in ("[1d:1h]", "[7d:1h] offset 1d", "[30d:1h] offset 1d"):
            found = query(f"avg_over_time(({reading['query']}){window})")
            values += [float(found[0]["value"][1])] if len(found) == 1 else []
        if len(values) != 3 or not all(map(math.isfinite, values)):
            lines.append(f"- reading:{name}, {reading['title']}: UNKNOWN, no value.")
            continue
        last, week, month = values
        if last > reading["limit"] * min(week, month):
            owner, by = decided.get(f"reading:{name}", (settings["default_owner"], None))
            until = f"by {by}" if by else "no decision yet"
            last_text, week_text, month_text = (f"{value:,.0f}" if value >= 100 else f"{value:.3g}" for value in values)
            lines.append(
                f"- reading:{name}, {reading['title']}: {last_text}. The 7 days before {week_text}, "
                f"the 30 days before {month_text}. Owner {owner}, {until}."
            )
    return lines


def section(
    *,
    now: datetime | None = None,
    fetch: Callable[[str, float], Mapping[str, Any]] = default_json_fetcher,
    card_body: Callable[[str, float], str] = _card_body,
    query: Callable[[str], list[dict[str, Any]]] = _prometheus,
) -> str:
    """The section's text. A source that cannot be read is named: silence never means that all is decided."""
    now = now or datetime.now(UTC)
    try:
        settings = load_config("health_round.yaml").data
    except _READ_ERRORS as exc:
        return f"Decisions due: UNKNOWN, the settings could not be read ({type(exc).__name__})."
    card, timeout_s, max_lines = settings["card"], settings["timeout_s"], settings["max_lines"]
    decided: dict[str, tuple[str, date]] = {}
    source = "the warnings"
    try:
        answer = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/ops/v1/alerts", timeout_s)
        if answer.get("status") != "ok":
            raise ValueError("alerts not ok")
        source = "the failed runs"
        errors = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/telemetry/v1/errors?hours=24", timeout_s)["result"]
        failures = errors["failures_by_code"]
        source = "the decisions on the card"
        decided = decisions(card_body(card, timeout_s))
        lines = due(answer["alerts"], failures, decided, now)
        text = [f"Decisions due: {len(lines)}. Write each into the table of {card}.", *lines[:max_lines]]
        if not lines:
            text = [f"Decisions due: none. Every warning and failure group has a decision in {card}."]
        elif len(lines) > max_lines:
            text.append(f"- and {len(lines) - max_lines} more")
    except _READ_ERRORS as exc:
        text = [f"Decisions due: UNKNOWN, {source} could not be read ({type(exc).__name__})."]
    try:
        readings = worse(settings, decided, query)
        text += [f"Readings that got clearly worse: {len(readings) or 'none'}.", *readings]
    except _READ_ERRORS as exc:
        text.append(f"Readings that got clearly worse: UNKNOWN, they could not be read ({type(exc).__name__}).")
    return "\n".join(text)
