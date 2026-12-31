"""List what nobody has decided and which readings got worse, for the daily process report (#2897)."""

from __future__ import annotations

import http.client
import math
import re
import sqlite3
import ssl
import subprocess
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from lu_machinery.common import github_client, json_depth
from lu_machinery.config_layer import load_config
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.review.model_catalog import load_model_catalog

DEFAULT_MONITOR_BASE_URL = "http://127.0.0.1:8765"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_JSON_MAX_DEPTH = 64


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def default_json_fetcher(url: str, timeout_s: float) -> Mapping[str, Any]:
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
    opener.addheaders = [("Accept", "application/json"), ("User-Agent", "health-round/1")]
    with opener.open(url, timeout=timeout_s) as resp:
        if getattr(resp, "status", 200) != 200:
            raise ValueError(f"monitor returned HTTP {getattr(resp, 'status', 'unknown')}")
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("monitor response exceeded size bound")
    parsed_json = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(parsed_json, Mapping):
        raise ValueError("monitor response is not a JSON object")
    return parsed_json

# Waiting for a place, a shift change and cancelled work are no faults (rule 6 of the card).
_NO_FAULT = re.compile(r"admission:|run:cancelled$|ci:cancelled$")


def _is_no_fault(key: str) -> bool:
    if _NO_FAULT.match(key):
        return True
    stage, sep, code = key.partition(":")
    return sep == ":" and stage == "run" and not counts_as_lost_work({"status": "no_deliverable", "settle_cause": code})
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
        if not _is_no_fault(key)
    ]
    lines = []
    for key, what, old in seen:
        if key not in decided:
            lines.append(f"- {key}: {what}. {'OLDER THAN A DAY, no decision' if old else 'New, no decision'}.")
        elif decided[key][1] < now.date():
            lines.append(f"- {key}: {what}. Its date has passed: {decided[key][1]}, owner {decided[key][0]}.")
    return lines


def catalog_due(notice_days: int, owner: str, now: datetime) -> list[str]:
    """One line from ``notice_days`` before the model catalog's review expires: then no release can be installed."""
    try:
        catalog = load_model_catalog()
        last = date.fromisoformat(catalog["reviewed_on"]) + timedelta(days=catalog["refresh_after_days"])
    except _READ_ERRORS as exc:
        return [f"- model catalog: UNKNOWN, its review date could not be read ({type(exc).__name__}). Owner {owner}."]
    if (last - now.date()).days > notice_days:
        return []
    return [f"- model catalog: review it again by {last}; after that no release can be installed. Owner {owner}."]


def _prometheus(query: str) -> list[dict[str, Any]]:
    from lu_machinery.api.ops_router import _prometheus_vector  # lazy-ok: loads the Monitor's routes

    return _prometheus_vector(query)


def worse(
    settings: Mapping[str, Any],
    decided: Mapping[str, tuple[str, date]] | None,
    query: Callable[[str], list[dict[str, Any]]],
) -> tuple[list[str], list[str]]:
    """A line per watched reading that is clearly above the week or the 30 days before, and one per other reading
    with an average that is UNKNOWN: not readable, or with too few hourly samples to stand for its days."""
    day, before = settings["min_hours_last_day"], settings["min_hours_before"]
    risen, unknown = [], []
    for name, reading in settings["readings"].items():
        values: list[float | None] = []
        for window, hours in (("[1d:1h]", day), ("[7d:1h] offset 1d", before), ("[30d:1h] offset 1d", before)):
            span = f"_over_time(({reading['query']}){window})"
            try:
                found = query(f"avg{span} and count{span} >= {hours}")
                value = float(found[0]["value"][1]) if len(found) == 1 else math.nan
            except _READ_ERRORS:
                value = math.nan
            values.append(value if math.isfinite(value) else None)
        last, week, month = values
        shown = ["UNKNOWN" if v is None else f"{v:,.0f}" if v >= 100 else f"{v:.3g}" for v in values]
        line = f"- reading:{name}, {reading['title']}: {shown[0]}. The 7 days before {shown[1]}, the 30 days before {shown[2]}."
        if last is not None and any(base is not None and last > reading["limit"] * base for base in (week, month)):
            owner, by = (decided or {}).get(f"reading:{name}", (settings["default_owner"], None))
            until = f"by {by}" if by else "the card could not be read" if decided is None else "no decision yet"
            risen.append(f"{line} Owner {owner}, {until}.")
        elif None in values:
            unknown.append(line)
    return risen, unknown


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
    catalog = catalog_due(settings["catalog_notice_days"], settings["default_owner"], now)
    decided: dict[str, tuple[str, date]] | None = None
    source = "the decisions on the card"
    try:
        decided = decisions(card_body(card, timeout_s))
        source = "the warnings"
        answer = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/ops/v1/alerts", timeout_s)
        if answer.get("status") != "ok":
            raise ValueError("alerts not ok")
        source = "the failed runs"
        errors = fetch(f"{DEFAULT_MONITOR_BASE_URL}/api/telemetry/v1/errors?hours=24", timeout_s)["result"]
        lines = [*catalog, *due(answer["alerts"], errors["failures_by_code"], decided, now)]
        text = [f"Decisions due: {len(lines)}. Write each into the table of {card}.", *lines[:max_lines]]
        if not lines:
            text = [f"Decisions due: none. Every warning and failure group has a decision in {card}."]
        elif len(lines) > max_lines:
            text.append(f"- and {len(lines) - max_lines} more")
    except _READ_ERRORS as exc:
        text = [f"Decisions due: UNKNOWN, {source} could not be read ({type(exc).__name__}).", *catalog]
    risen, unknown = worse(settings, decided, query)
    text += [f"Readings that got clearly worse: {len(risen) or 'none'}.", *risen]
    if unknown:
        text += [f"Readings that could not be judged fully: {len(unknown)}.", *unknown]
    return "\n".join(text)
