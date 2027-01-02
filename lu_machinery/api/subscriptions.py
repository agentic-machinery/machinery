"""Per-account subscription usage, resets and plan facts, for planning.

One reader, ``subscriptions_snapshot``, serves the machinery home page,
``GET /api/runtime/subscriptions`` and the console command
``python -m lu_machinery.api.subscriptions``. Every account is its own row,
grouped under its provider (``providers[].accounts[]``), so accounts of one
provider can be compared side by side. The reader takes its data only from:

* the background usage cache that the host's usage-cache timer writes every
  five minutes (``~/.cache/lu-usage/codexbar.json``; ``LU_USAGE_CACHE_FILE``
  overrides, empty means none). It holds one CodexBar reading per pool:
  Codex a and b, AGY and Grok+Cursor (shown as Grok bot). The AGY pool carries two
  quota groups, Gemini and Claude/GPT, as titled weekly and 5-hour windows;
  each group is its own row;
* the Monitor's validated per-account Claude and AGY b readings
  (``get_provider_usage_data(..., kick_refresh=False)``, which never probes).
  A process without the Monitor's scheduler, such as the console command,
  has none, and those accounts show as unknown. The existing Monitor scheduler
  owns Claude refresh; the page never reads the Claude rows of the
  external usage-cache writer. The Monitor also supplies Grok usage or a
  probe failure when the file has no fresh Grok quota reading;
* the operator's plan-facts file (``account_logins.plan_facts``).

It never calls CodexBar, a provider or the HTTP API. The fields follow
CodexBar's report: the weekly window, the pace (reserve or deficit, and
whether it lasts to the reset or when it runs out), the 5-hour session
window, the scoped windows (for example Fable only), credits and banked
resets. Where CodexBar reports no pace for a weekly window (AGY), the pace is
computed with the same algorithm (``compute_usage_pace``, a port of CodexBar's)
and marked ``source: computed``. Only a measured Claude session from the bound Monitor
probe is shown. A missing session is ``unknown`` with reason ``not_reported``.
Free text from the cache that looks like an email address is dropped.

Each section carries a ``status``: ``ok``, ``none`` (the provider has no such
thing) or ``unknown`` with a ``reason``. A missing number is ``null``, never
zero. A reading older than ``STALE_AFTER_S`` is ``stale`` and retains its numbers.
For Grok, a Monitor probe failure supplies the reason when no fresh reading is available.
"""

from __future__ import annotations

import argparse
import calendar
import json
import logging
import math
import os
import re
import stat
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NotRequired, TypedDict

import yaml
from prometheus_client.core import GaugeMetricFamily

from lu_machinery.agent_runtime.agy_accounts import agy_accounts_configured
from lu_machinery.api import state_helpers
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.config_layer.loader import ConfigLayerError, read_runtime_yaml
from lu_machinery.dispatcher import pool_pace
from lu_machinery.fleet import credit_lane, prepaid_status
from lu_machinery.fleet.prepaid_status import CREDIT_POOL_ACCOUNTS, api_credit_cycle_spends
from lu_machinery.review.model_catalog import grok_is_open

_ORIG_API_CREDIT_CYCLE_SPENDS = api_credit_cycle_spends
_ORIG_ITER_TASK_RECORD_STATS = prepaid_status.iter_task_record_stats
_CREDIT_SPEND_CACHE_TTL_S = 120.0


def _tasks_dir_stamp(tasks_dir: Path) -> tuple[int, int]:
    """Cheap stamp for credit-spend caching.

    When an ``archive/`` directory exists (production scale: 100k+ archived task files),
    key on ``archive/`` mtime alone so frequent writes to active tasks do not bust the
    120-second archive-spend cache every few seconds. On small/fixture directories without
    ``archive/``, include ``tasks_dir`` mtime so test writes invalidate immediately.
    """
    archive_dir = tasks_dir / "archive"
    try:
        archive_mtime = os.stat(archive_dir).st_mtime_ns
    except OSError:
        archive_mtime = 0
    if archive_mtime:
        return 0, archive_mtime
    try:
        root_mtime = os.stat(tasks_dir).st_mtime_ns
    except OSError:
        root_mtime = 0
    return root_mtime, 0


def _cached_api_credit_cycle_spends(
    tasks_dir: Path,
    starts: Mapping[tuple[str, str], date],
    *,
    now: datetime,
) -> dict[tuple[str, str], tuple[float, bool]]:
    """Cache full-archive credit spend scans for 120 s via ``state_helpers`` (cleared on ``cache_invalidate``)."""
    if (
        api_credit_cycle_spends is not _ORIG_API_CREDIT_CYCLE_SPENDS
        or prepaid_status.iter_task_record_stats is not _ORIG_ITER_TASK_RECORD_STATS
    ):
        return api_credit_cycle_spends(tasks_dir, starts, now=now)
    stamp = _tasks_dir_stamp(tasks_dir)
    starts_part = ",".join(f"{p}:{a}:{d.isoformat()}" for (p, a), d in sorted(starts.items()))
    cache_key = f"credit-cycle-spends:{os.fspath(tasks_dir)}:{stamp[0]}:{stamp[1]}:{starts_part}"
    result = state_helpers.cache_get_or_compute(
        cache_key,
        _CREDIT_SPEND_CACHE_TTL_S,
        lambda: api_credit_cycle_spends(tasks_dir, starts, now=now),
    )
    return dict(result)

from . import account_logins, panel_values
from .subscription_usage import (
    ON_PACE_BAND_PCT,
    PROVIDER_ERROR,
    compute_usage_pace,
    format_usage_pace_summary,
    get_provider_usage_data,
    pace_expected_pct,
    pace_is_deficit,
    pace_is_visible,
)

STALE_AFTER_S = 900
CACHE_ENV = "LU_USAGE_CACHE_FILE"
DRAIN_PLAN_ENV = "CTO_CODEX_DRAIN_FILE"
DRAIN_RESET_TOLERANCE_ENV = "CTO_DRAIN_RESET_TOLERANCE_S"
_CACHE_MAX_BYTES = 1 << 20
_WEEKLY_MINUTES = 10080
_SESSION_MINUTES = 300
_MAX_LIST = 10
_MAX_COUNT = 999
_MAX_ETA_S = 400 * 86400  # beyond any monthly or weekly window
_CLOCK_SKEW_S = 300  # a reading timestamped further ahead than this is not believed
# The cache writer records ``<ExceptionName>: <message>``; only a bare exception name is published.
_ERROR_KIND = re.compile(r"[A-Z][A-Za-z0-9]{1,39}")
# Only named usage counters and percentage values are public breakdown data.
_BREAKDOWN_LABELS = frozenset({"Cursor", "Grok", "Gemini", "Claude/GPT"})
_BREAKDOWN_PERCENT = re.compile(r"(?:100|[0-9]{1,2})(?:\.[0-9]+)?%")
_EMAIL_SHAPED = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")

# Both AGY b quota groups read the same Monitor /usage probe.
AGY_B_ACCOUNT = ("AGY b Gemini", "agy_b", "monitor", "gemini:b")
AGY_B_CLAUDE_GPT_ACCOUNT = ("AGY b Claude/GPT", "agy_b", "monitor", "gemini:b")
_AGY_B_ROWS = frozenset({AGY_B_ACCOUNT[0], AGY_B_CLAUDE_GPT_ACCOUNT[0]})
# Monitor rows that read the probe's Claude/GPT windows instead of its own (Gemini) windows.
_MONITOR_CLAUDE_GPT = frozenset({AGY_B_CLAUDE_GPT_ACCOUNT[0]})

# All supported identities, including optional accounts whose rows the snapshot selects.
# Provider id, provider label, accounts: (account, plan-facts key, source, source key)
PROVIDERS: tuple[tuple[str, str, tuple[tuple[str, str, str, str], ...]], ...] = (
    ("claude", "Claude", (("Claude a", "claude_a", "monitor", "claude:a"), ("Claude b", "claude_b", "monitor", "claude:b"))),
    ("codex", "Codex", (("Codex a", "codex_a", "cache", "Codex a"), ("Codex b", "codex_b", "cache", "Codex b"))),
    ("agy", "AGY", (("AGY Gemini", "agy", "cache", "AGY"), ("AGY Claude/GPT", "agy", "cache", "AGY"),
                    AGY_B_ACCOUNT, AGY_B_CLAUDE_GPT_ACCOUNT)),
    ("grok", "Grok", (("Grok bot", "grok", "cache", "Grok+Cursor"),)),
)


NO_MONITOR_READING = "no_monitor_reading"
GROK_USAGE_HTTP_503 = "grok_usage_http_503"
# A pool with quota groups: each account reads its group's titled "<group> weekly" and "<group> 5-hour" windows.
# CodexBar names the second group "Claude/GPT" or, since 2026-12-21, "Claude"; the first name found wins.
_CACHE_GROUPS = {"AGY Gemini": ("Gemini",), "AGY Claude/GPT": ("Claude/GPT", "Claude")}
# The external cache can mirror the weekly percent in its session slot (CodexBar 0.69).
_NO_CACHE_SESSION_PROVIDERS = frozenset({"claude", "codex"})
_ACCOUNT_NOTES = {
    "AGY Gemini": "Neon draws on the AGY pools.",
    "Codex a": "The Codex API credits belong to this account and renew with its monthly turnover.",
}
# Pools whose credits renew with the plan's monthly turnover.
_CREDITS_RENEW_WITH_PLAN = frozenset({"codex_a"})

MonitorReader = Callable[[str], Mapping[str, Any] | None]


def _monitor_reading(provider: str) -> Mapping[str, Any] | None:
    """The Monitor's cached reading; ``kick_refresh=False`` never starts a probe."""
    return get_provider_usage_data(provider, kick_refresh=False)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(value: Any) -> datetime | None:
    """An aware ISO time or an epoch (seconds, or milliseconds above 1e11), else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = _number(value)
        if seconds is None or seconds <= 0:
            return None
        try:
            return datetime.fromtimestamp(seconds / 1000 if seconds > 1e11 else seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not 0 < len(value) <= 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.astimezone(UTC) if moment.tzinfo is not None else None
    except (OverflowError, ValueError):  # out of range once normalized to UTC
        return None


def _number(value: Any) -> float | None:
    """A finite float, else ``None`` (an integer too large for a float is ``None``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _count(value: Any) -> int | None:
    """A non-negative integer count, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_COUNT:
        return None
    return value


def _after(moment: datetime, seconds: float | None) -> datetime | None:
    """``moment`` plus a non-negative number of seconds, or ``None`` when absent or out of range."""
    if seconds is None or not 0 <= seconds <= _MAX_ETA_S:
        return None
    try:
        return moment + timedelta(seconds=seconds)
    except OverflowError:  # past the last representable date
        return None


def _pct(value: Any) -> float | None:
    number = _number(value)
    return round(number, 1) if number is not None and 0 <= number <= 100 else None


def _text(value: Any, limit: int = 60) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and not _EMAIL_SHAPED.search(value):
        return value
    return None


def _dict(value: Any) -> dict[str, Any]:
    """The value when it is a JSON object, else empty."""
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    """At most ``_MAX_LIST`` entries of a list; anything else is empty."""
    return value[:_MAX_LIST] if isinstance(value, list) else []


def _unknown(reason: str) -> dict[str, Any]:
    return {"status": "unknown", "reason": reason}


def _window(label: str | None, used: Any, resets_at: Any, minutes: Any, now: datetime,
            description: Any = None) -> dict[str, Any]:
    used_pct = _pct(used)
    if used_pct is None:
        return {**_unknown("no_reading"), "label": label}
    # The cap compares this percent. used_pct is the one-decimal display, so a
    # reading that only rounds onto 99 is not at the cap.
    exact = _number(used)
    reset = _moment(resets_at)
    seconds = None if reset is None else int((reset - now).total_seconds())
    window_minutes = _number(minutes)
    return {
        "status": "ok",
        "label": label,
        "window_minutes": int(window_minutes) if window_minutes else None,
        "used_pct": used_pct,
        "used_pct_exact": exact,
        "left_pct": round(100 - used_pct, 1),
        "resets_at": _iso(reset) if reset else None,
        "resets_in_s": seconds,
        "reset_passed": seconds is not None and seconds <= 0,
        "reset_description": _text(description),
    }


def _pace(delta: float | None, expected: float | None, lasts: Any, runs_out: datetime | None,
          summary: Any, now: datetime, *, source: str = "provider") -> dict[str, Any]:
    def with_lasts(reason: str) -> dict[str, Any]:
        # An explicit lasts flag stays on a pace that is not a verdict. The cap
        # check then leaves a pool that will last cool; below the cap it stays unknown.
        row = _unknown(reason)
        if lasts is True:
            row["lasts_to_reset"] = True
        return row

    if isinstance(delta, bool) or not isinstance(delta, (int, float)) or not -100 <= delta <= 100:
        return with_lasts("not_reported")
    raw_expected = _number(expected)
    if expected is not None and (raw_expected is None or not 0 <= raw_expected <= 100):
        return with_lasts("not_reported")
    if raw_expected is not None and not pace_is_visible({"expected_pct": raw_expected}):
        # The visibility floor sees the provider's percentage. Rounding it onto
        # the floor would publish an early window as a pace verdict.
        return with_lasts("too_early_in_window")
    # ``state`` keeps the unrounded delta's side of the band. Headroom is rounded for display.
    state = "on_pace" if abs(delta) <= ON_PACE_BAND_PCT else "deficit" if delta > 0 else "reserve"
    lasts_to_reset = lasts if isinstance(lasts, bool) else None
    return {
        "status": "ok",
        "state": state,
        # Positive: percentage points in reserve; negative: in deficit.
        "headroom_pct": round(-delta, 1),
        "expected_used_pct": None if raw_expected is None else round(raw_expected, 1),
        "lasts_to_reset": lasts_to_reset,
        "runs_out_at": _iso(runs_out) if runs_out and lasts_to_reset is False else None,
        "runs_out_in_s": int((runs_out - now).total_seconds()) if runs_out and lasts_to_reset is False else None,
        "summary": _text(summary, 160),
        "source": source,
    }


def _reading(read_at: datetime | None, now: datetime, *, stale: bool = False) -> dict[str, Any]:
    if read_at is None:
        return {"status": "unknown", "read_at": None, "age_s": None, "reason": "no_reading"}
    age = max(0, int((now - read_at).total_seconds()))
    status = "stale" if stale or age > STALE_AFTER_S else "fresh"
    return {"status": status, "read_at": _iso(read_at), "age_s": age, "reason": None}


def _read_time(value: Any, now: datetime) -> tuple[datetime | None, str]:
    """The reading's time, or ``None`` and why: absent, unparseable or ahead of the clock."""
    read_at = _moment(value)
    if read_at is None:
        return None, "no_reading"
    if (read_at - now).total_seconds() > _CLOCK_SKEW_S:
        return None, "read_time_in_future"
    return read_at, ""


def _blank_usage(reason: str) -> dict[str, Any]:
    return {
        "weekly": _unknown(reason), "pace": _unknown(reason), "session": _unknown(reason),
        "extra_windows": [], "breakdown": [], "credits": _unknown(reason),
        "banked_resets": _unknown(reason), "provider_plan": None,
    }


def _computed_pace(weekly: Mapping[str, Any], read_at: datetime, now: datetime) -> dict[str, Any]:
    """CodexBar's pace algorithm applied to a weekly window, at the reading's time."""
    if weekly.get("status") != "ok":
        return _unknown("not_reported")
    if weekly.get("resets_at") is None:
        # The provider starts a week with its first use: an unused one has no reset time yet.
        return _unknown("too_early_in_window" if weekly.get("used_pct_exact") == 0 else "not_reported")
    pace = compute_usage_pace(weekly["used_pct"], weekly["resets_at"], window_minutes=weekly.get("window_minutes"),
                              now=read_at)
    if pace is None or not pace_is_visible(pace):
        return _unknown("too_early_in_window")
    runs_out = _after(read_at, _number(pace.get("eta_seconds")))
    return _pace(pace["delta_pct"], pace["expected_pct"], pace["will_last_to_reset"], runs_out,
                 format_usage_pace_summary(pace), now, source="computed")


# --- the usage cache (Claude, Codex, AGY, Grok+Cursor) ----------------------------------------------


def _cache_path() -> Path | None:
    if CACHE_ENV in os.environ:
        value = os.environ[CACHE_ENV]
        return Path(value) if value else None
    return Path.home() / ".cache" / "lu-usage" / "codexbar.json"


def _read_cache() -> tuple[Mapping[str, Any], dict[str, Any]]:
    path = _cache_path()
    if path is None:
        return {}, {"status": "not_configured", "written_at": None}
    try:
        with path.open("rb") as handle:
            raw = handle.read(_CACHE_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}, {"status": "missing", "written_at": None}
    except OSError:
        return {}, {"status": "unreadable", "written_at": None}
    try:
        data = json_depth.loads(raw, max_depth=512) if len(raw) <= _CACHE_MAX_BYTES else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("pools"), dict):
        return {}, {"status": "invalid", "written_at": None}
    pools: dict[str, Any] = data["pools"]
    written = _moment(data.get("written_at"))
    return pools, {"status": "ok", "written_at": _iso(written) if written else None}


def _cache_windows(usage: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {key: usage[key] for key in ("primary", "secondary", "tertiary") if isinstance(usage.get(key), dict)}


def _cache_usage(entry: Mapping[str, Any], read_at: datetime, now: datetime, *, provider: str,
                 group: tuple[str, ...] | None) -> dict[str, Any]:
    report = _dict(entry.get("usage"))
    usage = _dict(report.get("usage"))
    labels = _dict(report.get("rateWindowLabels"))
    windows = _cache_windows(usage)

    def window_from(label: str | None, raw: Mapping[str, Any]) -> dict[str, Any]:
        return _window(label, raw.get("usedPercent"), raw.get("resetsAt"), raw.get("windowMinutes"), now,
                       raw.get("resetDescription"))

    def window(key: str) -> dict[str, Any]:
        return window_from(_text(labels.get(key)) or key, windows[key])

    def shown(raw: Mapping[str, Any]) -> bool:
        """The external cache can mirror the weekly value into the session slot."""
        return not (provider in _NO_CACHE_SESSION_PROVIDERS and _number(raw.get("windowMinutes")) == _SESSION_MINUTES)

    titled = {}
    for extra in _items(usage.get("extraRateWindows")):
        if isinstance(extra, dict) and isinstance(extra.get("window"), dict) and _text(extra.get("title")):
            titled[extra["title"]] = extra["window"]
    result = _blank_usage("not_reported")
    weekly_key = None
    if group is not None:
        # One quota group of a shared pool: only its own titled windows; the plain windows repeat them.
        name = next((g for g in group if f"{g} weekly" in titled), group[0])
        weekly_raw, session_raw = titled.get(f"{name} weekly"), titled.get(f"{name} 5-hour")
        result["weekly"] = window_from("Weekly", weekly_raw) if weekly_raw else _unknown("no_weekly_window")
        result["session"] = window_from("Session", session_raw) if session_raw else {"status": "none"}
    else:
        weekly_key = next((k for k in ("secondary", "primary", "tertiary")
                           if windows.get(k, {}).get("windowMinutes") == _WEEKLY_MINUTES), None)
        session_key = next((k for k in ("primary", "secondary", "tertiary")
                            if windows.get(k, {}).get("windowMinutes") == _SESSION_MINUTES), None)
        result["weekly"] = window(weekly_key) if weekly_key else _unknown("no_weekly_window")
        if provider in _NO_CACHE_SESSION_PROVIDERS:
            result["session"] = _unknown("not_reported")
        else:
            result["session"] = window(session_key) if session_key else {"status": "none"}
        result["extra_windows"] = [window(k) for k in windows if k not in (weekly_key, session_key) and shown(windows[k])]
        result["extra_windows"] += [window_from(title, raw) for title, raw in titled.items() if shown(raw)]

    review = _dict(_dict(report.get("openaiDashboard")).get("codeReviewLimit"))
    if review and shown(review):
        result["extra_windows"].append(window_from("Code review", review))

    pace = _dict(report.get("pace")).get(weekly_key) if weekly_key else None
    if isinstance(pace, dict):
        # An omitted expected percentage is the elapsed fraction of the reset
        # instant the window reader already accepted, fractional seconds kept.
        # The display timestamp drops them. The raw cache value is not forwarded:
        # that path throws and blanks the account. A supplied value is passed
        # through, so a non-percentage stays unknown instead of being filled.
        if "expectedUsedPercent" not in pace or pace.get("expectedUsedPercent") is None:
            raw_reset = windows[weekly_key].get("resetsAt") if isinstance(weekly_key, str) else None
            accepted = _moment(raw_reset)
            expected = pace_expected_pct(
                {"resets_at": None if accepted is None else accepted.isoformat(),
                 "window_minutes": result["weekly"].get("window_minutes")},
                now=read_at)
        else:
            expected = pace.get("expectedUsedPercent")
        runs_out = _after(read_at, _number(pace.get("etaSeconds")))
        result["pace"] = _pace(_number(pace.get("deltaPercent")), expected,
                               pace.get("willLastToReset"), runs_out, pace.get("summary"), now)
    else:  # CodexBar gives no pace for this window (AGY): the same algorithm, computed here
        result["pace"] = _computed_pace(result["weekly"], read_at, now)

    credits = report.get("credits")
    balance = _number(credits.get("remaining")) if isinstance(credits, dict) else None
    if not isinstance(credits, dict):
        result["credits"] = {"status": "none"}
    elif credits.get("balanceReadSucceeded") is False or balance is None:
        # Older CodexBar reports omit the success flag; only an explicit failure voids the balance.
        result["credits"] = _unknown("balance_not_read")
    else:
        # Round for display only. A small positive balance is not depleted.
        result["credits"] = {"status": "ok", "balance": max(0.0, balance), "unit": "credits", "renews_on": None}

    banked = usage.get("codexResetCredits")
    if _count(banked) is not None:  # older CodexBar reports a bare count
        result["banked_resets"] = {"status": "ok", "source": "provider", "count": banked, "items": []}
    elif isinstance(banked, dict):
        listed = banked.get("credits")
        # A list counts only when complete and every entry carries a readable status.
        readable = (isinstance(listed, list) and len(listed) <= _MAX_LIST
                    and all(isinstance(c, dict) and _text(c.get("status"), 40) for c in listed))
        items = []
        for credit in _items(listed) if readable else []:
            if credit.get("status") == "available":
                expires = _moment(credit.get("expires_at"))
                items.append({"kind": _text(credit.get("title")) or _text(credit.get("reset_type")), "count": 1,
                              "expires_on": _iso(expires) if expires else None, "expired": bool(expires and expires < now)})
        count = _count(banked.get("availableCount"))
        if count is None and readable:
            count = len(items)
        if count is not None:
            result["banked_resets"] = {"status": "ok", "source": "provider", "count": count, "items": items}

    rows = []
    for group in _items(usage.get("details")):
        for row in _items(group.get("rows")) if isinstance(group, dict) else []:
            if (isinstance(row, dict) and isinstance(row.get("label"), str)
                    and row["label"] in _BREAKDOWN_LABELS
                    and isinstance(row.get("value"), str)
                    and _BREAKDOWN_PERCENT.fullmatch(row["value"])):
                rows.append({"label": row["label"], "value": row["value"]})
    result["breakdown"] = rows[:_MAX_LIST]
    result["provider_plan"] = _text(usage.get("loginMethod"), 40)
    return result


def _cache_account(entry: Any, now: datetime, *, provider: str,
                   group: tuple[str, ...] | None = None) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return {"reading": _reading(None, now), **_blank_usage("no_reading")}
    read_at, why = _read_time(entry.get("read_at"), now)
    reading = _reading(read_at, now)
    if read_at is None:
        reading["reason"] = why
    error_at = _moment(entry.get("error_at"))
    if entry.get("error") and error_at:
        # Only the error's kind: the message can carry provider output.
        head, separator, _ = str(entry["error"]).partition(":")
        kind = head if separator and _ERROR_KIND.fullmatch(head) else "error"
        reading["last_refresh_error"] = {"at": _iso(error_at), "kind": kind}
    if read_at is None:
        return {"reading": reading, **_blank_usage(why)}
    return {"reading": reading, **_cache_usage(entry, read_at, now, provider=provider, group=group)}


# --- the Monitor's in-memory reading (Claude) --------------------------------------------------------


def _monitor_window(label: str, raw: Any, read_at: datetime, now: datetime) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {**_unknown("no_reading"), "label": label}
    return _window(label, raw.get("used_pct"), raw.get("resets_at"), raw.get("window_minutes"), now,
                   raw.get("reset_description"))


def _monitor_account(record: Mapping[str, Any] | None, now: datetime, *, provider: str,
                     claude_gpt: bool = False) -> dict[str, Any]:
    """One Monitor-read account row; ``claude_gpt`` reads an AGY probe's Claude/GPT windows, not its own."""
    record = record if isinstance(record, Mapping) else {}
    freshness = record.get("freshness")
    read_at, why = _read_time(record.get("fetched_at"), now)
    if why == "read_time_in_future":
        return {"reading": {**_reading(None, now), "reason": why}, **_blank_usage(why)}
    if freshness not in ("fresh", "stale_last_good") or read_at is None:
        if not record or (record.get("last_failure_at") is None and record.get("failure_kind") in (None, "unavailable")):
            reason = NO_MONITOR_READING  # nothing read in this process yet (or no Monitor here)
        else:
            reason = PROVIDER_ERROR if record.get("auth_error") or record.get("error_code") else "no_reading"
        reading = {**_reading(None, now), "reason": reason}
        return {"reading": reading, **_blank_usage("no_reading")}
    reading = _reading(read_at, now, stale=freshness != "fresh")
    result = _blank_usage("not_reported")
    windows = _dict(record.get("claude_gpt_windows" if claude_gpt else "windows"))
    found = {raw.get("window_minutes"): raw for raw in windows.values() if isinstance(raw, dict)}
    weekly_raw, session_raw = found.get(_WEEKLY_MINUTES), found.get(_SESSION_MINUTES)
    result["weekly"] = _monitor_window("Weekly", weekly_raw, read_at, now)
    if provider == "codex" or (provider == "claude" and (not session_raw or session_raw.get("used_pct") is None)):
        result["session"] = _unknown("not_reported")
    else:
        result["session"] = _monitor_window("Session", session_raw, read_at, now) if session_raw else {"status": "none"}
    fable = _dict(record.get("fable_weekly"))
    if provider == "claude" and _number(fable.get("used_pct")) is not None:
        result["extra_windows"] = [_monitor_window("Fable only", fable, read_at, now)]
    result["pace"] = _computed_pace(result["weekly"], read_at, now)
    result["credits"] = {"status": "none"}
    return {"reading": reading, **result}


def _grok_monitor_usage(reader: MonitorReader, now: datetime) -> dict[str, Any] | None:
    """Use the Monitor's existing Grok observation when the file has no fresh quota."""
    try:
        record = reader("grok")
    except Exception:
        return None
    if record and record.get("last_failure_at"):
        reason = GROK_USAGE_HTTP_503 if record.get("last_failure_code") == 503 else PROVIDER_ERROR
        return {"reading": {**_reading(None, now), "reason": reason}, **_blank_usage(reason)}
    usage = _monitor_account(record, now, provider="grok")
    if usage["reading"]["status"] == "fresh" and usage["weekly"]["status"] == "ok":
        return usage
    return None


# --- plan facts and the snapshot --------------------------------------------------------------------


def _plan(facts: Mapping[str, Any], key: str, provider_plan: str | None) -> dict[str, Any]:
    row = (facts.get("pools") or {}).get(key)
    if not isinstance(row, Mapping):
        reason = facts.get("reason") or "not_in_plan_facts"
        return {"status": "unknown", "reason": reason, "name": provider_plan,
                "name_source": "provider" if provider_plan else None}
    # The provider's own plan name wins; the file only fills what the provider lacks.
    name = provider_plan or row.get("plan")
    return {
        "status": "ok", "reason": None, "name": name,
        "name_source": "provider" if provider_plan else "plan_facts" if name else None,
        **{field: row.get(field) for field in ("renews_on", "next_renewal_on", "days_to_renewal", "cancelled",
                                               "ends_on", "days_to_end", "ended")},
    }


def _banked_from_facts(facts: Mapping[str, Any], key: str) -> dict[str, Any]:
    row = (facts.get("pools") or {}).get(key)
    items = row.get("banked_resets") if isinstance(row, Mapping) else None
    if items is None:
        return _unknown(facts.get("reason") or "not_in_plan_facts")
    live = [item for item in items if not item["expired"]]
    return {"status": "ok", "source": "plan_facts", "count": sum(item["count"] for item in live), "items": items}


def subscriptions_snapshot(*, now: datetime | None = None, monitor_reader: MonitorReader | None = None) -> dict[str, Any]:
    """Every pool's usage, pace, windows, credits, banked resets and plan facts; reads caches and files only."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    reader = monitor_reader or _monitor_reading
    cache, cache_status = _read_cache()
    facts = account_logins.plan_facts(now.date())
    monitor: dict[str, Mapping[str, Any] | None] = {}
    providers = []
    agy_b_configured = agy_accounts_configured()
    for provider, label, accounts in PROVIDERS:
        rows = []
        for account, key, source, source_key in accounts:
            if not agy_b_configured and account in _AGY_B_ROWS:
                continue
            usage_source = "usage_cache" if source == "cache" else "monitor"
            if source != "cache" and source_key not in monitor:
                try:
                    monitor[source_key] = reader(source_key)
                except Exception:  # one broken reading must not blank the others
                    monitor[source_key] = None
            try:
                if source == "cache":
                    usage = _cache_account(cache.get(source_key), now, provider=provider,
                                           group=_CACHE_GROUPS.get(account))
                    if provider == "grok" and (usage["reading"]["status"] != "fresh" or usage["weekly"]["status"] != "ok"):
                        fallback = _grok_monitor_usage(reader, now)
                        if fallback is not None:
                            usage, usage_source = fallback, "monitor"
                        elif usage["reading"]["status"] == "fresh":
                            reason = "no_weekly_window"
                            usage = {"reading": {**_reading(None, now), "reason": reason}, **_blank_usage(reason)}
                    if (usage_source == "usage_cache" and cache_status["status"] != "ok"
                            and usage["reading"]["status"] == "unknown"):
                        usage["reading"]["reason"] = f"usage_cache_{cache_status['status']}"
                else:
                    usage = _monitor_account(monitor[source_key], now, provider=provider,
                                             claude_gpt=account in _MONITOR_CLAUDE_GPT)
            except Exception:  # an unforeseen malformed reading is unknown for this account only
                usage = {"reading": {**_reading(None, now), "reason": "unreadable_reading"},
                         **_blank_usage("unreadable_reading")}
            provider_plan = usage.pop("provider_plan")
            if usage["banked_resets"].get("status") != "ok":
                usage["banked_resets"] = _banked_from_facts(facts, key)
            plan = _plan(facts, key, provider_plan)
            if key in _CREDITS_RENEW_WITH_PLAN and usage["credits"].get("status") == "ok":
                usage["credits"]["renews_on"] = plan.get("next_renewal_on")
            rows.append({
                "account": account, "plan_key": key, "source": usage_source,
                **usage, "plan": plan, "note": _ACCOUNT_NOTES.get(account),
            })
        providers.append({"provider": provider, "label": label, "accounts": rows})
    return {
        "generated_at": _iso(now),
        "stale_after_s": STALE_AFTER_S,
        "sources": {"usage_cache": cache_status, "plan_facts": {"status": "ok" if facts["reason"] is None else "unknown",
                                                                 "reason": facts["reason"]}},
        "providers": providers,
    }


def age_snapshot(snapshot: dict[str, Any], elapsed_s: float) -> dict[str, Any]:
    """Age the routing-budget copy without changing the cached account snapshot."""
    providers = []
    for provider in snapshot["providers"]:
        accounts = []
        for account in provider["accounts"]:
            reading = account["reading"]
            if reading["age_s"] is not None:
                age_s = reading["age_s"] + elapsed_s
                status = reading["status"]
                if status == "fresh" and age_s > snapshot["stale_after_s"]:
                    status = "stale"
                reading = {**reading, "age_s": age_s, "status": status}
            accounts.append({**account, "reading": reading})
        providers.append({**provider, "accounts": accounts})
    return {**snapshot, "providers": providers}


# --- one pace verdict per pool, for routing, alerts and the page -----------------------------------


# The routing pool id of each account row; AGY's two quota groups are separate pools.
POOL_IDS = {
    "Claude a": "claude:a", "Claude b": "claude:b", "Codex a": "codex:a", "Codex b": "codex:b",
    "AGY Gemini": "agy:gemini", "AGY Claude/GPT": "agy:claude_gpt", "Grok bot": "grok",
    "AGY b Gemini": "agy:gemini:b", "AGY b Claude/GPT": "agy:claude_gpt:b",
}


GROK_POOL = POOL_IDS["Grok bot"]
GROK_SHARED_ACCOUNT = "Grok bot & agents"


def account_display_name(account: str) -> str:
    """Public row name for ``account``: names both users once a Grok model is open (#3980)."""
    return GROK_SHARED_ACCOUNT if account == "Grok bot" and grok_is_open() else account


def grok_shared_use(
    row: Mapping[str, Any], pool_state: Mapping[str, Any] | None, *, now: datetime,
    tasks_dir: Path | None = None, history_points: Iterable[tuple[float, datetime, datetime]] | None = None,
) -> dict[str, Any] | None:
    """Shared Grok weekly breakdown using :mod:`pool_burn_attribution`, or ``None`` while Grok is closed."""
    if not grok_is_open():
        return None
    owner_reserve = _number((pool_state or {}).get("owner_reserve_pct"))

    def _result(status: str, total: float | None, agents: float | None, bot: float | None, reason: str | None) -> dict[str, Any]:
        return {
            "status": status, "account_label": GROK_SHARED_ACCOUNT,
            "total_used_pct": None if total is None else round(total, 1),
            "owner_reserve_pct": owner_reserve, "agents_used_pct": agents, "bot_and_others_used_pct": bot,
            "estimated": True, "source": "pool_burn_attribution", "reason": reason,
        }

    reading, weekly = _dict(row.get("reading")), _dict(row.get("weekly"))
    read_at = _moment(reading.get("read_at"))
    fresh = reading.get("status") == "fresh" and read_at is not None and (now - read_at).total_seconds() <= STALE_AFTER_S
    used = _window_used_pct(weekly) if fresh and weekly.get("status") == "ok" else None
    reset = _moment(weekly.get("resets_at")) if fresh and weekly.get("status") == "ok" else None
    if not fresh or used is None or reset is None or read_at is None:
        return _result("unknown", None, None, None, "stale_reading" if reading.get("status") == "stale" else "no_reading")
    window_start = _moment((pool_state or {}).get("window_started_at")) or (
        reset - timedelta(minutes=weekly.get("window_minutes") or _WEEKLY_MINUTES))
    from lu_machinery.agent_identity import normalize_seat  # noqa: PLC0415
    from lu_machinery.common.task_store_paths import listed_task_store  # noqa: PLC0415

    from . import pool_burn_attribution as pba  # noqa: PLC0415  # lazy-ok: avoid import cycle

    def _drew(record: Mapping[str, Any]) -> bool:
        return (normalize_seat(str(record.get("agent") or "")) in {"grok", "cursor"}
                and record.get("never_started_reason") is None and pba._in_window(record, window_start, read_at))

    try:
        if tasks_dir is None or not tasks_dir.is_dir():
            return _result("unknown", used, None, None, "tasks_unavailable")
        batch = pba.collector_task_batch(tasks_dir)
        since = window_start.timestamp()
        listed: list[dict[str, Any]] = []
        if batch is not None:
            for directory, listing in batch.directories().items():
                if listing.failures or listing.moving or any(changed >= since for _, changed in listing.stranded.values()):
                    return _result("unknown", used, None, None, "tasks_unreadable")
                for version in listing.files.values():
                    if directory.name == pba.ARCHIVE_DIR_NAME and version.info.st_mtime < since:
                        continue
                    if isinstance(version.data, str):
                        return _result("unknown", used, None, None, "tasks_unreadable")
                    if version.data is not None and _drew(version.data):
                        listed.append(version.data)
        else:
            with listed_task_store(tasks_dir, include_archive=True) as store_listing:
                if store_listing.failures or store_listing.moving or any(
                        changed >= since for _, changed in store_listing.stranded.values()):
                    return _result("unknown", used, None, None, "tasks_unreadable")
                for directory, (dir_fd, entries) in store_listing.directories.items():
                    for name, inode in entries:
                        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_ino != inode:
                            return _result("unknown", used, None, None, "tasks_unreadable")
                        if directory.name == pba.ARCHIVE_DIR_NAME and info.st_mtime < since:
                            continue
                        record = pba.read_cached_task_record(
                            directory / name, tasks_dir=tasks_dir, display_unknown_schema=True, retain=False)
                        if record is not None and _drew(record):
                            listed.append(record)
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for record in listed:
            st = record.get("status")
            if pba._run(record) not in found or not (isinstance(st, str) and st in pba._ACTIVE):
                found[pba._run(record)] = record
    except (OSError, ValueError, RuntimeError):
        return _result("unknown", used, None, None, "tasks_unreadable")
    runs: dict[str, dict[str, Any]] = {}
    for record in found.values():
        started = _moment(record.get("started_at"))
        status = record.get("status")
        active = isinstance(status, str) and status in pba._ACTIVE
        finished = None if active else _moment(record.get("finished_at"))
        if started is None or started > read_at or (finished is not None and finished <= window_start):
            continue
        counts = pba.usage_counts(record.get("usage"), pba._harness(record))
        tokens = counts.total if counts is not None and counts.output is not None and (counts.total or 0) > 0 else None
        runs[f"{record.get('task_id')}:{record.get('run_nonce')}"] = {
            "start": started.timestamp(), "end": None if active or finished is None else finished.timestamp(), "tokens": tokens,
        }
    if not runs:
        return _result("ok", used, 0.0, round(used, 1), None)
    if any(run["end"] is None or run["tokens"] is None for run in runs.values()):
        return _result("unknown", used, None, None, "unmeasured_runs")
    raw_points = _quota_history(GROK_POOL) if history_points is None else list(history_points)
    reset_ts = reset.timestamp()
    by_ts = {pt_at.timestamp(): max(0.0, 100.0 - float(pt_used)) for pt_used, pt_reset, pt_at in raw_points
             if window_start <= pt_at <= read_at and abs((pt_reset - reset).total_seconds()) <= _RESET_JITTER_S}
    by_ts.setdefault(read_at.timestamp(), max(0.0, 100.0 - used))
    costs = pba.attributed_costs([(ts, rem, reset_ts) for ts, rem in sorted(by_ts.items())], runs)
    if set(costs) != set(runs):
        return _result("unknown", used, None, None, "attribution_incomplete")
    agents_pct = round(min(used, max(0.0, sum(costs.values()))), 1)
    return _result("ok", used, agents_pct, round(max(0.0, used - agents_pct), 1), None)


def watch_only_pools() -> frozenset[str]:
    """The pools that only the owner uses: Grok's while the catalog lets no Grok model run, else none (#3980).

    Such a row is shown and its early end is reported to the CTO, but no list that work is chosen from names it, and
    its missing reading leaves no section incomplete. Once a Grok model is open the fleet shares the pool with the
    bot, and it is paced like the others. An unreadable catalog runs no model, so the pool is then only watched.
    """
    return frozenset() if grok_is_open() else frozenset({GROK_POOL})


def is_watch_only(account: object) -> bool:
    """Whether this account row is there for watching only (:func:`watch_only_pools`)."""
    return isinstance(account, str) and POOL_IDS.get(account) in watch_only_pools()


def shown_pool_ids() -> dict[str, str]:
    """:func:`active_pool_ids` without the closed and the watch-only accounts: what limit and steering lists show."""
    hidden = closed_pools() | watch_only_pools()
    return {account: pool for account, pool in active_pool_ids().items() if pool not in hidden}


def paced_pool_ids() -> dict[str, str]:
    """:func:`active_pool_ids` without the closed accounts: every account whose weekly pace is shown."""
    closed = closed_pools()
    return {account: pool for account, pool in active_pool_ids().items() if pool not in closed}


def closed_pools() -> frozenset[str]:
    """``closed_pools`` of the pace config; an unusable config closes nothing."""
    return frozenset((pace_config_or_none() or {}).get("closed_pools", ()))


def active_pool_ids() -> dict[str, str]:
    """``POOL_IDS`` of the fleet as configured: AGY account b's pools only while its binding file exists."""
    if agy_accounts_configured():
        return dict(POOL_IDS)
    return {account: pool for account, pool in POOL_IDS.items() if account not in _AGY_B_ROWS}


# These are meter facts. Dispatcher pacing (#3103) applies the window budgets after the hard gates.
POOL_STATUSES = ("cool", "near_cap", "unknown")
POOL_TARGET_REASONS = ("reset", "plan", "plan_stale", "plan_invalid")
PLAN_PROBLEMS = ("file_unreadable", "entry_unreadable", "deadline_passed", "other_window", "setting_invalid")
POOL_TARGET_VERDICTS = ("behind", "on_target", "exhausted", "unknown")
POOL_PACE_REASONS = frozenset({
    "lasts_to_reset", "on_pace", "too_early_in_window", "runs_out_before_reset",
    "weekly_used_up", "session_used_up", "cto_reserve", "conserve", "spend_down",
    "no_reading", "read_time_in_future", NO_MONITOR_READING, PROVIDER_ERROR, GROK_USAGE_HTTP_503, "unreadable_reading",
    "usage_cache_missing", "usage_cache_not_configured", "usage_cache_unreadable", "usage_cache_invalid",
    "no_weekly_window", "not_reported", "no_pace", "last_to_reset_unknown", "no_account_row", "stale_reading",
    "runs_out_before_target", "behind_target", "on_target",
    # credit pools (:func:`credit_pool_status`)
    "unmeasured", "credit_used_up", "credit_expiring_unspent",
})
_EXHAUSTED_USED_PCT = credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT  # the one routing near-cap line (#2216)
_EARLY_RUNOUT_TOLERANCE_S = 3600
_MIN_PROJECTED_UNSPENT_PCT = 2.0
_LEGACY_DRAIN_KEYS = {account: POOL_IDS[account] for account in ("Codex a", "Codex b")}
_DRAIN_PLAN_FIELDS = {"after", "deadline", "window_resets_at", "conserve", "cto_reserve_pct", "reset_at"}
# Only the Claude accounts carry the CTO seat, so only their entries may hold a reserve for it.
_CTO_RESERVE_POOLS = frozenset({"claude:a", "claude:b"})


class DrainPlan(TypedDict):
    window_resets_at: str
    deadline: str | None
    after: str | None
    conserve: bool
    cto_reserve_pct: float | None
    reset_at: NotRequired[str | None]


def _unique_plan_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate drain plan key")
        result[key] = value
    return result


def _parse_drain_plan(raw: Any, pool: str) -> DrainPlan | None:
    """One pool entry, or None when it is invalid.

    ``cto_reserve_pct`` (Claude pools only) is the weekly percent left that worker spend may not
    take: the CTO seat's share until the window resets. ``reset_at`` records an early reset of that window
    that the meter readings did not show. With either, ``deadline`` is optional.
    """
    if not isinstance(raw, dict) or raw.keys() - _DRAIN_PLAN_FIELDS:
        return None
    conserve = raw.get("conserve", False)
    if not isinstance(conserve, bool):
        return None
    reserve = raw.get("cto_reserve_pct")
    if "cto_reserve_pct" in raw and (
        pool not in _CTO_RESERVE_POOLS or isinstance(reserve, bool) or not isinstance(reserve, (int, float))
        or not 0.0 < reserve < 100.0
    ):
        return None
    # The file uses timezone-aware ISO timestamps, including the observed reset
    # binding. An old unbound Codex entry is visible as invalid until migrated.
    reset = _moment(raw["window_resets_at"]) if isinstance(raw.get("window_resets_at"), str) else None
    deadline = _moment(raw["deadline"]) if isinstance(raw.get("deadline"), str) else None
    after = _moment(raw["after"]) if isinstance(raw.get("after"), str) else None
    recorded = _moment(raw["reset_at"]) if isinstance(raw.get("reset_at"), str) else None
    if reset is None or ("reset_at" in raw and (recorded is None or recorded >= reset)):
        return None
    if deadline is None and ("deadline" in raw or not (conserve or reserve is not None or recorded is not None)):
        return None
    if (raw.get("after") is not None and after is None) or (after is not None and after >= (deadline or reset)):
        return None
    if deadline is not None and deadline >= reset:
        return None
    return DrainPlan(
        window_resets_at=reset.isoformat(), deadline=deadline.isoformat() if deadline else None,
        after=after.isoformat() if after else None, conserve=conserve,
        cto_reserve_pct=None if reserve is None else float(reserve),
        reset_at=recorded.isoformat() if recorded else None,
    )


def read_drain_plans() -> dict[str, DrainPlan | None]:
    """Read the optional drain file once. A present null value marks an invalid pool plan."""
    setting = os.environ.get(DRAIN_PLAN_ENV)
    if not setting:
        return {}
    try:
        fd = os.open(setting, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(_CACHE_MAX_BYTES + 1) if stat.S_ISREG(os.fstat(handle.fileno()).st_mode) else b""
        document = (json_depth.loads(data, max_depth=3, object_pairs_hook=_unique_plan_keys)
                    if len(data) <= _CACHE_MAX_BYTES else None)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        document = None
    valid_pools = POOL_IDS.values()
    if not isinstance(document, dict) or any(
        _LEGACY_DRAIN_KEYS.get(key, key) not in valid_pools for key in document
    ):
        return dict.fromkeys(valid_pools)
    entries: dict[str, Any] = document
    plans: dict[str, DrainPlan | None] = {}
    for key, raw in entries.items():
        pool = _LEGACY_DRAIN_KEYS.get(key, key)
        plans[pool] = None if pool in plans else _parse_drain_plan(raw, pool)
    return plans


def _binding_problem(plan: DrainPlan, reset: datetime | None) -> str | None:
    """Why this entry does not belong to the window the meter is in (:data:`PLAN_PROBLEMS`), or ``None``."""
    try:
        tolerance_s = int(os.environ.get(DRAIN_RESET_TOLERANCE_ENV, "300"))
    except ValueError:
        return "setting_invalid"
    if not 0 <= tolerance_s < 3600:
        return "setting_invalid"
    bound = _moment(plan["window_resets_at"])
    if reset is None or bound is None or abs((bound - reset).total_seconds()) > tolerance_s:
        return "other_window"
    return None


def _pool_target(
    pool: str | None,
    reset: datetime | None,
    plans: Mapping[str, DrainPlan | None],
    now: datetime,
    model_target: datetime | None = None,
    early_reset: datetime | None = None,
) -> tuple[datetime | None, str, bool, float | None, datetime | None]:
    """The effective target, its reason, the conserve flag, the CTO reserve and the deadline of a bound plan.

    Only a bound plan's deadline replaces the pool's own target: its reset model's target
    (``model_target``) when the pace file models the pool, else the meter reset. An early reset
    under the plan's own window (``early_reset``) ends the deadline: it was set to spend an
    allowance that is gone. Only a plan whose ``after`` is not before that reset was set for the
    new allowance and keeps it. The plan's closure and reserve do not depend on the deadline.
    The deadline is None until ``after`` and without a bound plan; once it has passed it is no
    target any more, but it is still returned: all of the allowance was meant to be spent by then.
    """
    base = model_target or reset
    if pool is None or pool not in plans:
        return base, "reset", False, None, None
    plan = plans[pool]
    if plan is None:
        return base, "plan_invalid", False, None, None
    # Keep the CTO reserve even when the plan's binding or target is unusable.
    reserve = plan["cto_reserve_pct"]
    deadline, after = _moment(plan["deadline"]), _moment(plan["after"])
    if deadline is None and not plan["conserve"] and reserve is None:
        return base, "reset", False, None, None  # the entry only records an early reset: in no week does it steer
    if (problem := _binding_problem(plan, reset)) is not None:
        return base, "plan_stale" if problem == "other_window" else "plan_invalid", False, reserve, None
    if deadline is not None and early_reset is not None and (after is None or after < early_reset):
        if not plan["conserve"] and reserve is None:
            return base, "reset", False, None, None
        deadline = None
    target = deadline or base
    if target is None or target <= now:
        return base, "plan_invalid", False, reserve, deadline
    if after is not None and now < after:
        return base, "reset", False, reserve, None
    return target, "plan", plan["conserve"], reserve, deadline


def _percent_in_range(value: Any, *, low: float = 0.0, high: float = 100.0) -> bool:
    number = _number(value)
    return number is not None and low <= number <= high


HEADROOM_STATUSES = frozenset({"red", "amber", "green", "runs_out", "unknown"})
HEADROOM_REASONS = frozenset({
    "stale", "no_reading", "no_weekly", "reset_passed", "runs_out_before_reset", "weekly_used_up",
    "recent_use_unknown", "reset_unknown", "headroom_config_unavailable", "unspent_urgent",
    "unspent_headroom", "on_pace",
})
_NO_FORECAST = {
    "stale": "the reading is too old", "no_weekly": "the weekly use is not reported",
    "reset_passed": "the reset has passed and there is no new reading yet",
    "reset_unknown": "the time of the next reset is not known",
    "recent_use_unknown": "there is not yet an hour of readings since the last reset",
}


def _day_and_time(moment: datetime) -> str:
    return f"{moment.day} {calendar.month_abbr[moment.month]} {moment:%H:%M} UTC"


def _rough_span(seconds: float) -> str:
    hours = max(1, round(seconds / 3600))
    count, unit = (round(hours / 24), "day") if hours >= 36 else (hours, "hour")  # not-a-parameter: wording
    return f"{count} {unit}{'' if count == 1 else 's'}"


def speed_text(runs_out: datetime | None, short_s: float | None, left: str, end: str = "at the reset") -> str:
    """What happens at the measured speed: used up at a time, or ``left`` over at the end."""
    if runs_out is None:
        return f"at this speed {left} is left over {end}"
    early = f", {_rough_span(short_s)} too early" if short_s is not None else ""
    return f"at this speed used up on {_day_and_time(runs_out)}{early}"


def forecast_text(forecast: Mapping[str, Any]) -> str:
    """The one plain sentence for a forecast, built from its own fields only."""
    used = _number(forecast.get("used_pct"))
    start = "" if used is None else f"used {used:g} %, "
    reason, left = str(forecast.get("reason")), _number(forecast.get("projected_left_pct"))
    if reason == "weekly_used_up":
        return "used up"
    if reason in _NO_FORECAST or left is None:
        return f"{start}no forecast: {_NO_FORECAST.get(reason, 'there is no reading')}"
    if forecast.get("burn_pct_per_hour") == 0:
        start += "nothing in the last hours, "
    runs_out = _moment(forecast.get("runs_out_at"))
    return start + speed_text(runs_out, _number(forecast.get("short_s")), f"{left:g} %",
                              "at the plan's deadline" if forecast.get("ends_with") == "plan" else "at the reset")


def account_word(
    verdict: str, *, used_pct: float | None, left_at_end_pct: float | None, short_s: float | None,
    back_at: datetime | None, now: datetime,
) -> tuple[str, str]:
    """The kind and the words of one row of the account table, from the numbers that the row shows.

    Only the pages read them. Routing reads ``verdict``, which calls an account ``ok`` that loses up to
    ``TOO_SLOW_EXPIRE_PCT`` at its reset, or that has almost nothing left and its reset near.
    """
    empty = verdict == "used_up" or (used_pct is not None and used_pct > pool_pace.EXHAUSTED_USED_PCT)
    if back_at is not None and back_at <= now:  # the meter does not show the new week yet
        due = f"reset due since {back_at:%H:%M} UTC"
        return ("used_up", f"used up, {due}") if empty else ("unknown", due)
    if verdict == "unknown":
        return "unknown", "unknown"
    if empty:
        if back_at is None:
            return "used_up", "used up"
        same_day = back_at.astimezone(UTC).date() == now.astimezone(UTC).date()
        return "used_up", f"used up, back at {f'{back_at:%H:%M} UTC' if same_day else _day_and_time(back_at)}"
    if verdict == "too_fast":
        return "too_fast", "empty too early" if short_s is None else f"empty {_rough_span(short_s)} too early"
    if left_at_end_pct is not None and left_at_end_pct > ON_PACE_BAND_PCT:
        return "too_slow", f"about {left_at_end_pct:.0f} % will be left"
    return "ok", "on plan"


def _headroom(status: str, reason: str, leftover: int | None = None, resets: float | None = None,
              **measured: Any) -> dict[str, Any]:
    result = {"status": status, "reason": reason, "projected_left_pct": leftover, "resets_in_s": resets,
              "used_pct": None, "burn_pct_per_hour": None, "runs_out_at": None, "short_s": None,
              "ends_with": None, **measured}
    return {**result, "text": forecast_text(result)}


def public_forecast(raw: Any) -> dict[str, Any]:
    """A forecast with checked fields only. Its sentence is written again from them, never copied."""
    row = panel_values.mapping(raw)
    public = {
        **panel_values.scalars(row, numbers=("projected_left_pct", "resets_in_s", "used_pct", "burn_pct_per_hour", "short_s"),
                               times=("runs_out_at",)),
        "status": panel_values.choice(row.get("status"), HEADROOM_STATUSES, "unknown"),
        "reason": panel_values.choice(row.get("reason"), HEADROOM_REASONS),
        "ends_with": panel_values.choice(row.get("ends_with"), {"plan", "reset"}),
    }
    if public.get("projected_left_pct") is not None and public.get("burn_pct_per_hour") is None and public["reason"] != "weekly_used_up":
        # A row stored by an older Monitor projects from the whole week, not from a measured speed.
        return _headroom("unknown", "recent_use_unknown", resets=public.get("resets_in_s"), used_pct=public.get("used_pct"))
    return {**public, "text": forecast_text(public)}


def _forecast(
    reading: Mapping[str, Any], weekly: Mapping[str, Any], burn: float | None, deadline: datetime | None,
    thresholds: Mapping[str, float] | None, now: datetime,
) -> dict[str, Any]:
    """What is left of the weekly allowance at its reset, or when it runs out: the only forecast there is.

    Delegates to :func:`lu_machinery.dispatcher.pool_pace.account_verdict` so the API, pages, and
    dispatcher share one verdict computation. ``burn`` is the use measured over the last three hours
    since the last real reset (:meth:`PaceReadings.recent_burn`); without it there is no number.
    A bound plan's coming ``deadline`` ends the forecast instead of the reset.
    """
    read_at = _moment(reading.get("read_at"))
    weekly_ok = weekly.get("status") == "ok"
    used = _window_used_pct(weekly) if weekly_ok else None
    row: dict[str, Any] = {}
    if weekly_ok and used is not None:
        row = {
            "used_pct": weekly.get("used_pct"),
            "used_pct_exact": used,
            "weekly_resets_at": weekly.get("resets_at"),
            "reset_passed": weekly.get("reset_passed"),
        }
    verdict = pool_pace.account_verdict(
        row,
        now,
        burn_pct_per_hour=burn,
        use_row_burn=False,
        too_slow_pct=pool_pace.TOO_SLOW_EXPIRE_PCT,
        read_at=read_at,
        reading_status=str(reading.get("status") or ""),
        reading_age_s=reading.get("age_s"),
        reading_reason=reading.get("reason"),
        deadline_at=deadline,
    )
    resets = verdict["resets_in_s"]
    shown = verdict["used_pct"]
    kind = verdict["verdict"]
    if kind == "unknown":
        reason = verdict["reason"] or "no_reading"
        if reason == "stale_reading":
            return _headroom("unknown", "stale")
        if reason == "no_reading":
            return _headroom("unknown", "no_reading")
        if reason == "no_weekly" or read_at is None:
            return _headroom("unknown", "no_weekly")
        if reason == "reset_passed":
            return _headroom("unknown", "reset_passed", resets=resets)
        if reason == "reset_unknown":
            return _headroom("unknown", "reset_unknown", used_pct=shown)
        return _headroom("unknown", "recent_use_unknown", resets=resets, used_pct=shown)
    if kind == "used_up":
        return _headroom("runs_out", "weekly_used_up", 0, resets, used_pct=shown, burn_pct_per_hour=burn)
    measured = {"used_pct": shown, "burn_pct_per_hour": burn, "ends_with": verdict["ends_with"]}
    if kind == "too_fast":
        return _headroom(
            "runs_out", "runs_out_before_reset", 0, resets, **measured,
            runs_out_at=verdict["runs_out_at"], short_s=verdict["runs_out_before_reset_s"],
        )
    raw_expire = verdict["projected_expire_pct"]
    leftover = math.floor(max(0.0, raw_expire if raw_expire is not None else 0.0) + 0.5)
    if thresholds is None:
        return _headroom("unknown", "headroom_config_unavailable", leftover, resets, **measured)
    reset = _moment(weekly.get("resets_at"))
    by_plan = deadline is not None and reset is not None and now < deadline < reset
    end = deadline if by_plan and deadline is not None else reset
    ends_in = (end - now).total_seconds() if end is not None else 0.0
    if kind == "ok":
        return _headroom("green", "on_pace", leftover, resets, **measured)
    if ends_in <= thresholds["urgent_reset_hours"] * 3600:
        return _headroom("red", "unspent_urgent", leftover, resets, **measured)
    return _headroom("amber", "unspent_headroom", leftover, resets, **measured)


def _pace_row_readable(pace: Mapping[str, Any]) -> bool:
    """An ``ok`` pace row carries numeric percentages. A boolean or string is not a verdict."""
    if not _percent_in_range(pace.get("headroom_pct"), low=-100.0, high=100.0):
        return False
    expected = pace.get("expected_used_pct")
    return expected is None or _percent_in_range(expected)


def _routing_deficit(pace: Mapping[str, Any]) -> bool | None:
    """The routing pace verdict for a page pace row: :func:`pace_is_deficit`, not a second band.

    ``state`` was classified from the unrounded delta, so a value whose displayed headroom
    rounds onto the band boundary stays on the side ``state`` already chose.
    """
    lasts = pace.get("lasts_to_reset")
    state = pace.get("state")
    if state == "on_pace":
        delta: float | None = 0.0
    elif state == "deficit":
        delta = ON_PACE_BAND_PCT + 0.1
    elif state == "reserve":
        delta = -(ON_PACE_BAND_PCT + 0.1)
    else:
        headroom = pace.get("headroom_pct")
        delta = None if isinstance(headroom, bool) or not isinstance(headroom, (int, float)) else -float(headroom)
    expected = pace.get("expected_used_pct")
    return pace_is_deficit({
        "expected_pct": expected,
        "delta_pct": delta,
        "will_last_to_reset": lasts if isinstance(lasts, bool) else None,
    })


def _window_used_pct(window: Mapping[str, Any]) -> float | None:
    """A window's used percent in 0..100, else None.

    ``used_pct`` is rounded for display. The cap uses the percent the window
    accepted, and falls back to the display value for a row that has none.
    """
    used = _number(window.get("used_pct_exact"))
    if used is None or not 0.0 <= used <= 100.0:
        used = _number(window.get("used_pct"))
    return used if used is not None and 0.0 <= used <= 100.0 else None


def _window_used_up(window: Mapping[str, Any]) -> bool:
    """A readable window at the cap whose reset has not passed (a passed reset describes the old window)."""
    if window.get("status") != "ok" or window.get("reset_passed") is not False:
        return False
    used = _window_used_pct(window)
    return used is not None and used >= _EXHAUSTED_USED_PCT


# --- reset models and credit pools (config/pool_pace.yaml) ------------------------------------------

PACE_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "pool_pace.yaml"
PACE_CONFIG_SCHEMA = "pool-pace.v1"
RESET_MODELS = ("fixed_anchor", "rolling")
CREDIT_USES = ("dispatch", "api_batch")
# plan_credits: the account row's measured credits. dispatch_token_estimate: the pool's amount less the
# spend of its route's settled dispatches this cycle, priced from their token usage (:func:`api_credit_cycle_spends`).
CREDIT_READINGS = ("plan_credits", "dispatch_token_estimate")
CREDIT_UNITS = ("USD", "credits")
# What keeps a credit pool from being paced: its balance, its renewal date or its burn is not measured.
CREDIT_UNMEASURED = ("balance", "target", "burn")
_MAX_WINDOW_HOURS = 24 * 31
# A drain plan's observed reset may differ from the meter's by this much and still be the same window.
_RESET_JITTER_S = 300.0
# A fresh used percent this far below the last fresh reading of the same window is an early reset.
_EARLY_RESET_DROP_PCT = 5.0
# Two readings of one unchanged meter differ by less: stored ones are rounded, live ones exact.
_METER_NOISE_PCT = 1.0  # not-a-parameter: one step of a whole-point meter
# Twelve series of about 250 bytes every ten minutes: over a week of quota-history samples.
_QUOTA_HISTORY_TAIL_BYTES = 4 * 1024 * 1024  # not-a-parameter: read bound, over one weekly window
# A measured credit burn needs a baseline reading at least this old.
_MIN_CREDIT_BURN_S = 3600.0
# A burn measured over less than this since an early reset is too early for a forecast.
_EARLY_RESET_SETTLE_S = 3600.0  # not-a-parameter: the shortest span that one whole-point meter step does not dominate
# The forecast's speed is the use over the last three hours (#3584), and never from before the last reset.
# If a sparse meter has no baseline inside three hours, fall back to at most six hours.
_RECENT_USE = timedelta(hours=pool_pace.VERDICT_BURN_WINDOW_HOURS)  # not-a-parameter: owner rule (#3584)
_RECENT_USE_FALLBACK = timedelta(hours=6)  # not-a-parameter: sparse meter fallback when no 3h baseline exists
# A recorded early reset and one seen on the meter are the same when the meter shows it this soon after.
_SAME_RESET = timedelta(hours=2)  # not-a-parameter: stored readings are up to an hour apart
# A window first read this soon after its start was watched from the start: no early reset was missed.
_WATCHED_FROM_START_S = 3600.0
# Where a pool's window start comes from (``window_start_source``): the meter's reset (a rolling
# window, or a fixed anchor watched since its start), an early reset seen on the meter, or the
# anchor alone because neither this Monitor process nor the quota history watched the window from
# its start (an early reset before the first reading is not known).
WINDOW_START_SOURCES = ("meter", "early_reset", "anchor_fallback")
# What set a pool's target (``target_source``): a bound drain plan's deadline, the reset model, or
# the meter reset.
TARGET_SOURCES = ("plan", "model", "reset")
_CREDIT_POOL_ID = re.compile(r"[a-z][a-z0-9_-]{0,15}(?::[a-z0-9_-]{1,24}){1,3}")


def is_credit_pool_id(value: object) -> bool:
    """A credit pool id the pace file may use: lower-case, colon-separated, never a subscription pool id."""
    return isinstance(value, str) and bool(_CREDIT_POOL_ID.fullmatch(value)) and value not in POOL_IDS.values()


class PaceConfigError(ValueError):
    """The pace file is missing, unreadable or invalid. The message is a fixed code."""

    def __init__(self, code: str, *, field: str = "<root>") -> None:
        super().__init__(code)
        self.field = field


def _config_route(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    if (not isinstance(raw, dict) or set(raw) != {"agent", "account"}
            or not all(isinstance(value, str) and 0 < len(value) <= 16 for value in raw.values())):
        raise PaceConfigError("pace_config_invalid")
    return {"agent": raw["agent"], "account": raw["account"]}


def _config_hours(raw: Any, *, required: bool, limit: float = _MAX_WINDOW_HOURS) -> float | None:
    if raw is None and not required:
        return None
    hours = _number(raw)
    if hours is None or not 0 < hours <= limit:
        raise PaceConfigError("pace_config_invalid")
    return hours


def _subscription_model(pool: Any, raw: Any) -> dict[str, Any]:
    keys = {"route", "reset_model", "window_hours", "deplete_within_hours", "owner_reserve_pct",
            "spend_down", "reserved_for_reviews"}
    if (pool not in POOL_IDS.values() or not isinstance(raw, dict) or raw.keys() - keys
            or raw.get("reset_model") not in RESET_MODELS):
        raise PaceConfigError("pace_config_invalid")
    window = _config_hours(raw.get("window_hours"), required=True)
    route = _config_route(raw.get("route"))
    if route is None or window is None:
        raise PaceConfigError("pace_config_invalid")
    owner_reserve = None
    if raw.get("owner_reserve_pct") is not None:
        owner_reserve = _number(raw["owner_reserve_pct"])
        if owner_reserve is None or not 0.0 <= owner_reserve < 100.0:
            raise PaceConfigError("pace_config_invalid")
    spend_down = raw.get("spend_down", False)
    if type(spend_down) is not bool:
        raise PaceConfigError("pace_config_invalid")
    reserved_for_reviews = raw.get("reserved_for_reviews", False)
    if type(reserved_for_reviews) is not bool:
        raise PaceConfigError("pace_config_invalid")
    return {
        "route": route, "reset_model": raw["reset_model"], "window_hours": window,
        "deplete_within_hours": _config_hours(raw.get("deplete_within_hours"), required=False, limit=window),
        "owner_reserve_pct": owner_reserve,
        "spend_down": spend_down,
        "reserved_for_reviews": reserved_for_reviews,
    }


def _credit_auto_drain(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    keys = {"enabled", "daily_usd_cap", "owner_approval_ref"}
    if not isinstance(raw, dict) or raw.keys() != keys:
        raise PaceConfigError("pace_config_invalid")
    if type(raw["enabled"]) is not bool:
        raise PaceConfigError("pace_config_invalid")
    cap = _number(raw["daily_usd_cap"])
    ref = raw["owner_approval_ref"]
    if cap is None or cap <= 0 or not isinstance(ref, str) or not ref.strip():
        raise PaceConfigError("pace_config_invalid")
    return {"enabled": raw["enabled"], "daily_usd_cap": cap, "owner_approval_ref": ref.strip()}


def _credit_model(pool: Any, raw: Any) -> dict[str, Any]:
    required_keys = {"account", "use", "route", "enabled", "amount", "unit", "reading", "renewal_anchor"}
    allowed_keys = required_keys | {"credit_auto_drain"}
    if (not is_credit_pool_id(pool) or not isinstance(raw, dict)
            or not required_keys <= raw.keys() or raw.keys() - allowed_keys
            or not isinstance(raw["account"], str) or raw["account"] not in POOL_IDS or raw["use"] not in CREDIT_USES or type(raw["enabled"]) is not bool or raw["unit"] not in CREDIT_UNITS
            or (raw["reading"] is not None and raw["reading"] not in CREDIT_READINGS)):
        raise PaceConfigError("pace_config_invalid")
    route = _config_route(raw["route"])
    # Provider terms keep API credits off agent CLIs: only a dispatch-use pool names a route.
    if (route is None) != (raw["use"] == "api_batch"):
        raise PaceConfigError("pace_config_invalid")
    amount = None if raw["amount"] is None else _number(raw["amount"])
    if raw["amount"] is not None and (amount is None or amount <= 0):
        raise PaceConfigError("pace_config_invalid")
    # The token estimate is a USD spend of the route's runs: the balance is the cycle's USD amount less it.
    # It counts whole UTC days, so a renewal anchor must fall on a UTC midnight.
    anchor_moment = _moment(raw["renewal_anchor"]) if isinstance(raw["renewal_anchor"], str) else None
    if raw["reading"] == "dispatch_token_estimate" and (
            amount is None or raw["unit"] != "USD" or route is None
            or route["account"] not in CREDIT_POOL_ACCOUNTS.get(route["agent"], {})
            or (anchor_moment is not None and anchor_moment != anchor_moment.replace(hour=0, minute=0, second=0, microsecond=0))):
        raise PaceConfigError("pace_config_invalid")
    anchor = raw["renewal_anchor"]
    if anchor is not None and (not isinstance(anchor, str) or _moment(anchor) is None):
        raise PaceConfigError("pace_config_invalid")
    return {
        "account": raw["account"], "use": raw["use"], "route": route, "enabled": raw["enabled"],
        "amount": amount, "unit": raw["unit"], "reading": raw["reading"], "renewal_anchor": anchor,
        "credit_auto_drain": _credit_auto_drain(raw.get("credit_auto_drain")),
    }


def _headroom_thresholds(raw: Any) -> dict[str, float] | None:
    required = {"material_leftover_pct", "urgent_reset_hours"}
    optional = {"final_day_hours", "final_day_leftover_pct"}
    if not isinstance(raw, dict) or not required <= raw.keys() or raw.keys() - (required | optional):
        return None
    material = _number(raw["material_leftover_pct"])
    urgent = _number(raw["urgent_reset_hours"])
    if material is None or not 0 < material <= 100 or urgent is None or not 0 < urgent <= _MAX_WINDOW_HOURS:
        return None
    result: dict[str, float] = {"material_leftover_pct": material, "urgent_reset_hours": urgent}
    has_final_hours = "final_day_hours" in raw and raw["final_day_hours"] is not None
    has_final_leftover = "final_day_leftover_pct" in raw and raw["final_day_leftover_pct"] is not None
    if has_final_hours or has_final_leftover:
        if not (has_final_hours and has_final_leftover):
            return None
        final_hours = _number(raw["final_day_hours"])
        final_leftover = _number(raw["final_day_leftover_pct"])
        if (
            final_hours is None or not 0 < final_hours <= _MAX_WINDOW_HOURS
            or final_leftover is None or not 0 < final_leftover <= 100
        ):
            return None
        result["final_day_hours"] = final_hours
        result["final_day_leftover_pct"] = final_leftover
    return result


def read_pace_config(path: Path | None = None) -> dict[str, Any]:
    """The validated pace file; :class:`PaceConfigError` for anything unreadable or invalid."""
    try:
        data = read_runtime_yaml(path or PACE_CONFIG_PATH)
    except (OSError, ConfigLayerError, UnicodeDecodeError, yaml.YAMLError):
        raise PaceConfigError("pace_config_unreadable") from None
    return parse_pace_config(data)


def _account_watch_config(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"enabled": True}
    if (not isinstance(raw, dict) or "enabled" not in raw or raw.keys() - {"enabled", "verdict_hold_seconds"}
            or type(raw["enabled"]) is not bool):
        raise PaceConfigError("pace_config_invalid", field="account_watch")
    out: dict[str, Any] = {"enabled": raw["enabled"]}
    if "verdict_hold_seconds" in raw:
        hold = _number(raw["verdict_hold_seconds"])
        if hold is None or hold <= 0:
            raise PaceConfigError("pace_config_invalid", field="account_watch")
        out["verdict_hold_seconds"] = hold
    return out


def _pacing_config(raw: Any, credits: Mapping[str, Any]) -> dict[str, Any]:
    """Reject partial policies and mistyped switches, including in private overlays."""
    error = PaceConfigError("pace_config_invalid", field="pacing")
    if not isinstance(raw, dict) or raw.keys() != {
        "modes", "windows", "lead_seconds", "expected_children", "priority_reserve_pct", "situations",
    }:
        raise error
    modes = raw["modes"]
    if not isinstance(modes, dict) or any(
        (pool not in POOL_IDS.values() and pool not in credits) or mode not in ("enforce", "shadow")
        for pool, mode in modes.items()
    ):
        raise error
    if (type(raw["lead_seconds"]) is not int or not 0 < raw["lead_seconds"] <= 18000
            or type(raw["expected_children"]) is not int or not 0 <= raw["expected_children"] <= 100
            or not _percent_in_range(raw["priority_reserve_pct"])):
        raise error
    windows = raw["windows"]
    if not isinstance(windows, dict) or windows.keys() != {"weekly", "five_hour", "USD", "credits"}:
        raise error
    for bounds in windows.values():
        if (not isinstance(bounds, dict) or bounds.keys() != {"floor", "cold", "ceiling", "burst", "uncertainty"}
                or any(_number(value) is None for value in bounds.values())
                or not 0 < bounds["floor"] <= bounds["cold"] <= bounds["ceiling"] <= bounds["burst"]
                or bounds["uncertainty"] <= 0):
            raise error
    rows = raw["situations"]
    if not isinstance(rows, dict) or not rows:
        raise error
    for key, row in rows.items():
        if (not isinstance(key, str) or not key or not isinstance(row, dict)
                or row.keys() != {"detector", "response", "owner", "test"}
                or not all(isinstance(value, str) and value.strip() for value in row.values())
                or row["response"] not in ("take more", "hold", "route to next in row",
                                           "stop early with handoff", "mark unavailable")):
            raise error
    return raw


def protected_balance(row: Mapping[str, Any], owner: float | None = None) -> float:
    """One weekly floor for standby forecasts and dispatch, including a bound CTO reserve."""
    return max(100.0 - credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT, _number(row.get("cto_reserve_pct")) or 0.0,
               owner if owner is not None else (_number(row.get("owner_reserve_pct")) or 0.0))


def parse_pace_config(data: Any) -> dict[str, Any]:
    """Validate pool decisions before an edited document becomes the last good version."""
    if (not isinstance(data, dict) or data.get("schema_version") != PACE_CONFIG_SCHEMA
            or data.keys() - {"schema_version", "subscription_pools", "credit_pools", "unspent_headroom", "account_watch", "pacing",
                             "closed_pools"}):
        raise PaceConfigError("pace_config_invalid")
    closed = data.get("closed_pools", [])
    if not isinstance(closed, list) or any(pool not in POOL_IDS.values() for pool in closed):
        raise PaceConfigError("pace_config_invalid", field="closed_pools")
    # An absent or empty (null) section is an empty map; any other non-mapping value is invalid.
    subscriptions_raw = {} if data.get("subscription_pools") is None else data["subscription_pools"]
    credits_raw = {} if data.get("credit_pools") is None else data["credit_pools"]
    if not isinstance(subscriptions_raw, dict) or not isinstance(credits_raw, dict):
        raise PaceConfigError("pace_config_invalid")
    credit_pools = {}
    for pool, raw in credits_raw.items():
        try:
            credit_pools[pool] = _credit_model(pool, raw)
        except PaceConfigError as exc:
            raise PaceConfigError("pace_config_invalid", field=f"credit_pools.{pool}") from exc
    # One route's runs pay one token-estimate pool: a second pool on it would count the same spend twice.
    estimated = [(model["route"]["agent"], model["route"]["account"]) for model in credit_pools.values()
                 if model["reading"] == "dispatch_token_estimate"]
    if len(estimated) != len(set(estimated)):
        raise PaceConfigError("pace_config_invalid", field="credit_pools")
    subscription_pools = {}
    for pool, raw in subscriptions_raw.items():
        try:
            subscription_pools[pool] = _subscription_model(pool, raw)
        except PaceConfigError as exc:
            raise PaceConfigError("pace_config_invalid", field=f"subscription_pools.{pool}") from exc
    return {
        "subscription_pools": subscription_pools,
        "credit_pools": credit_pools,
        "closed_pools": closed,
        # A bad display threshold withholds the warning without changing any routing model.
        "unspent_headroom": _headroom_thresholds(data.get("unspent_headroom")),
        "account_watch": _account_watch_config(data.get("account_watch")),
        "pacing": _pacing_config(data["pacing"], credit_pools) if "pacing" in data else None,
    }


def pace_config_or_none(path: Path | None = None) -> dict[str, Any] | None:
    """:func:`read_pace_config`, or ``None`` when it is unusable: pools keep their meter reset."""
    try:
        return read_pace_config(path)
    except PaceConfigError as exc:
        logging.getLogger(__name__).warning("pool pace config unusable (%s); pools keep their meter reset", exc)
        return None


class PaceReadings:
    """The last fresh readings per pool, kept by the Monitor process that serves pool verdicts.

    They detect what one reading cannot say: an early reset under an unmoved anchor (the used
    percent drops) and burn for credit pools without a stored spend history. A restart forgets
    these observations; ``history(pool)`` (:func:`_quota_history`) then gives the stored readings a
    pool's first reading is compared with, so an early reset before the restart is still known.
    Claude credit burn uses settled dispatch records independently of them.
    """

    def __init__(self, history: Callable[[str], Iterable[tuple[float, datetime, datetime]]] | None = None) -> None:
        self._history = history
        self._lock = threading.Lock()
        # pool -> (used percent, reset, read time, this window's early resets (read time and used percent of each),
        #          first read of this window)
        self._windows: dict[str, tuple[float, datetime, datetime, tuple[tuple[datetime, float], ...], datetime]] = {}
        # pool -> (read time, used percent, reset) of the last hours, oldest first
        self._recent: dict[str, list[tuple[datetime, float, datetime]]] = {}
        # pool -> its cycle end and (balance, read time) of the last hours, oldest first, since a renewal or top-up
        self._credits: dict[str, tuple[datetime | None, list[tuple[float, datetime]]]] = {}

    def window_start(
        self, pool: str, used: float, reset: datetime, read_at: datetime, window: timedelta,
        recorded: datetime | None = None,
    ) -> tuple[datetime, str, float | None]:
        """A window's start, its source (:data:`WINDOW_START_SOURCES`) and its baseline.

        The anchor's window, or a later early reset seen on the meter (whether or not the reset
        date moved). A window this process did not watch from its start keeps the anchor's start
        as ``anchor_fallback``. The baseline is the used percent the meter showed at an early
        reset (``None`` otherwise): use since that reset is the rise above it, never the level
        itself. ``recorded`` is an early reset the operator wrote down (a plan's ``reset_at``),
        for one the readings did not show or showed late.
        """
        derived = reset - window
        started, first_seen = self.observe(pool, used, reset, read_at)
        if (recorded is not None and derived < recorded <= read_at
                and (started is None or started[0] - recorded <= _SAME_RESET)):
            return recorded, "early_reset", 0.0
        if started is not None and derived < started[0] < reset:
            return started[0], "early_reset", started[1]
        watched = (first_seen - derived).total_seconds() <= _WATCHED_FROM_START_S
        return derived, "meter" if watched else "anchor_fallback", None

    def observe(
        self, pool: str, used: float, reset: datetime, read_at: datetime,
    ) -> tuple[tuple[datetime, float] | None, datetime]:
        """Take one reading, after the stored ones when it is the pool's first: see :meth:`_observe`."""
        with self._lock:
            if pool not in self._windows and self._history is not None:
                for stored in self._history(pool):
                    self._observe(pool, *stored)
            return self._observe(pool, used, reset, read_at)

    def recent_burn(
        self, pool: str, used: float, reset: datetime, read_at: datetime, since: datetime | None = None,
    ) -> float | None:
        """Percentage points used per hour over the last three hours (``_RECENT_USE``) up to this reading.

        Falls back up to ``_RECENT_USE_FALLBACK`` only when no baseline at least an hour old exists inside
        ``_RECENT_USE`` and no reset occurred in between. ``None`` with less than an hour of readings since
        the last reset. ``since`` is a recorded early reset: the allowance was full then, so it is the first
        point when it is among the last hours. A fall by less than ``_METER_NOISE_PCT`` is no reset; one that
        small is told by ``since``, or costs the speed under a point. Only readings before this one count:
        a caller may judge a kept reading after another one saw a reset.
        """
        with self._lock:
            history = [point for point in self._recent.get(pool, []) if read_at - _RECENT_USE_FALLBACK <= point[0] < read_at]
        all_points: list[tuple[datetime, float]] = []
        later = used
        for at, level, end in reversed(history):
            # Less used later on, or another weekly date, is a reset in between: the measured use starts after it.
            if level - later >= _METER_NOISE_PCT or abs((end - reset).total_seconds()) > _RESET_JITTER_S:
                break
            all_points.insert(0, (at, level))
            later = level

        def _within(span: timedelta) -> list[tuple[datetime, float]]:
            pts = [point for point in all_points if point[0] >= read_at - span]
            if since is not None and read_at - span <= since:
                pts = [(since, 0.0), *(point for point in pts if point[0] > since)]
            return pts

        points = _within(_RECENT_USE)
        if not points or (read_at - points[0][0]).total_seconds() < _EARLY_RESET_SETTLE_S:
            # Only widen beyond 3h when no reset intervened inside the 3h window.
            if since is not None and read_at - _RECENT_USE <= since:
                return None
            if history and (not all_points or all_points[0][0] > read_at - _RECENT_USE) and len(all_points) < len(history):
                # A reset happened inside the 3h window: wait for an hour of post-reset readings.
                return None
            points = _within(_RECENT_USE_FALLBACK)
        if not points or (read_at - points[0][0]).total_seconds() < _EARLY_RESET_SETTLE_S:
            return None
        start, before = points[0]
        return max(0.0, used - before) * 3600.0 / (read_at - start).total_seconds()

    def _observe(
        self, pool: str, used: float, reset: datetime, read_at: datetime,
        *, window: timedelta = timedelta(minutes=_WEEKLY_MINUTES),
    ) -> tuple[tuple[datetime, float] | None, datetime]:
        """Take one reading of the pool's window: its early reset, if one was seen, and its first read."""
        last = self._windows.get(pool)
        resets: tuple[tuple[datetime, float], ...] = ()
        first_seen = read_at
        same = last is not None and abs((reset - last[1]).total_seconds()) <= _RESET_JITTER_S
        if last is None or read_at > last[2]:
            # Twice the fallback span: a reading that is judged again later still finds its own last hours.
            self._recent[pool] = [*(point for point in self._recent.get(pool, []) if point[0] >= read_at - 2 * _RECENT_USE_FALLBACK),
                                  (read_at, used, reset)]
        if last is not None and same:
            first_seen = min(last[4], read_at)
            resets = last[3]
            if read_at > last[2] and used <= last[0] - _EARLY_RESET_DROP_PCT:
                resets = (*resets, (read_at, used))
        elif (last is not None and read_at > last[2] and last[2] < last[1]
              and used <= last[0] - _EARLY_RESET_DROP_PCT
              and last[2] > reset - window + timedelta(seconds=_RESET_JITTER_S)
              and abs(((reset - window) - last[1]).total_seconds()) > _RESET_JITTER_S):
            # Usage dropped back toward zero while the reset date also shifted by less than a full window.
            resets = ((read_at, used),)
        if last is None or read_at >= last[2]:
            self._windows[pool] = (used, reset, read_at, resets, first_seen)
        # The last one up to this reading: a kept reading may be judged after a later reset was seen.
        return next((seen for seen in reversed(resets) if seen[0] <= read_at), None), first_seen

    def credit_burn(self, pool: str, balance: float, read_at: datetime, cycle: datetime | None = None) -> float | None:
        """Units per hour spent over the last hours (``_RECENT_USE``); ``None`` until an hour is measured.

        ``cycle`` is the credit cycle's end: a reading in another cycle never measures against the
        last cycle's baseline, even when the balance did not rise across the renewal.
        """
        with self._lock:
            known, points = self._credits.get(pool, (cycle, []))
            if points and read_at < points[-1][1]:
                return None  # an older reading never moves the baseline
            if known != cycle or (points and balance > points[-1][0]):
                points = []  # a renewal or a top-up starts a new baseline
            points = [*(point for point in points if read_at - _RECENT_USE <= point[1] < read_at), (balance, read_at)]
            self._credits[pool] = (cycle, points)
        before, start = points[0]
        elapsed = (read_at - start).total_seconds()
        return None if elapsed < _MIN_CREDIT_BURN_S else (before - balance) * 3600.0 / elapsed


def _quota_history(pool: str) -> list[tuple[float, datetime, datetime]]:
    """The pool's stored weekly readings, oldest first: used percent, reset, read time.

    The samples of ``fleet/quota_history.py``, under the pool's own slot (``POOL_HISTORY_SLOT``). Only the
    newest ones are read, over a week of them. A missing or unreadable file gives none, as before a
    restart was covered: the window then keeps its anchor's start.
    """
    from lu_machinery.fleet import quota_history  # noqa: PLC0415  # lazy-ok: only a process's first reading needs it
    from lu_machinery.fleet.account_watch import POOL_HISTORY_SLOT  # noqa: PLC0415  # lazy-ok: as above

    slot = POOL_HISTORY_SLOT.get(pool, pool)
    try:
        with quota_history.default_path().open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - _QUOTA_HISTORY_TAIL_BYTES))
            lines = handle.read().split(b"\n")
    except OSError:
        return []
    marker = json.dumps(slot).encode()
    points = []
    for line in lines:
        if marker not in line:
            continue
        try:
            sample = quota_history._validate(json_depth.loads(line, max_depth=2))  # not-a-parameter: a sample is one flat object
        except (TypeError, ValueError, RecursionError):  # a damaged line, or the cut first one
            continue
        if sample is None or (sample["slot"], sample["window"], sample["status"]) != (slot, "weekly", "known"):
            continue
        reset, read_at = _moment(sample["resets_at"]), _moment(sample["source_observed_at"])
        if reset is not None and read_at is not None:
            points.append((float(sample["used_percent"]), reset, read_at))
    return sorted(points, key=lambda point: point[2])


# The Monitor process's readings: routing-budget and the Prometheus collector share them.
READINGS = PaceReadings(_quota_history)


def _model_target(model: Mapping[str, Any], reset: datetime, window_start: datetime, now: datetime) -> datetime:
    """The reset model's target: ``deplete_within_hours`` after the window start, then the reset."""
    within = model.get("deplete_within_hours")
    if within is not None and (target := window_start + timedelta(hours=within)) > now:
        return min(target, reset)
    return reset


def _next_monthly(anchor: datetime, now: datetime) -> datetime | None:
    """The first monthly recurrence of ``anchor`` after ``now``, its day clamped to the month's end."""
    months = (now.year - anchor.year) * 12 + now.month - anchor.month - 1
    for step in range(max(months, 0), max(months, 0) + 3):
        year, month = divmod(anchor.month - 1 + step, 12)
        year += anchor.year
        if not 1 <= year <= 9998:
            return None
        moment = anchor.replace(year=year, month=month + 1, day=min(anchor.day, calendar.monthrange(year, month + 1)[1]))
        if moment > now:
            return moment
    return None


def _plan_day(value: object) -> datetime | None:
    """A plan-facts ``YYYY-MM-DD`` date as its UTC midnight, or ``None``."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    except ValueError:
        return None


def free_reset_passed(expires: object, now: datetime) -> bool:
    """Whether a free reset can no longer be used. A bare day counts to its end; without a readable date it has not passed."""
    day = _plan_day(expires)
    end = day + timedelta(days=1) if day is not None else _moment(expires)  # not-a-parameter: the end of that day
    return end is not None and end <= now


def _month_back(moment: datetime, day: int) -> datetime | None:
    """``moment`` one month earlier on the recurrence's ``day``, clamped to that month's end."""
    year, month = (moment.year, moment.month - 1) if moment.month > 1 else (moment.year - 1, 12)
    if year < 1:
        return None
    return moment.replace(year=year, month=month, day=min(day, calendar.monthrange(year, month)[1]))


def _credit_cycle(plan: Mapping[str, Any], anchor: str | None, now: datetime) -> tuple[datetime, datetime] | None:
    """The current cycle's start and end: the account's plan renewal, else the anchor's monthly recurrence.

    A plan renewal date covers its whole UTC day (plan facts count it as 0 days away), so a cycle
    runs from the day after the previous renewal to the end of the next one. The previous renewal
    recurs on the plan's billing day (``renews_on``), clamped to its month: billing on the 30th
    renews on February 28 and starts the March cycle on March 1. An anchor keeps its time of day.
    """
    renewal = _plan_day(plan.get("next_renewal_on")) if plan.get("status") == "ok" else None
    if renewal is not None:
        billing = _plan_day(plan.get("renews_on")) or renewal
        previous = _month_back(renewal, billing.day)
        end = renewal + timedelta(days=1)
        return (previous + timedelta(days=1), end) if previous is not None and end > now else None
    moment = _moment(anchor) if anchor is not None else None
    anchor_end = None if moment is None else moment if moment > now else _next_monthly(moment, now)
    start = None if moment is None or anchor_end is None else _month_back(anchor_end, moment.day)
    return (start, anchor_end) if start is not None and anchor_end is not None else None


def credit_pool_status(
    pool: str, model: Mapping[str, Any], row: Mapping[str, Any], *, now: datetime,
    readings: PaceReadings | None = None, spend: tuple[float, bool] | None = None,
) -> dict[str, Any]:
    """One credit pool's verdict. Its pace is in percent of the remaining balance per hour.

    ``cool`` needs a measured balance, a renewal date and a measured burn. Otherwise the pool is
    ``unknown``, its ``pace_reason`` is ``unmeasured`` and ``unmeasured`` names what is missing
    (:data:`CREDIT_UNMEASURED`). A used-up balance is ``near_cap``. Only a ``use: dispatch`` pool
    has a ``route``; an ``api_batch`` pool is reported and never routed. A ``dispatch_token_estimate``
    pool takes ``spend``, its route's (USD this cycle, lower bound) from :func:`api_credit_cycle_spends`,
    as ``usage_usd`` and ``spend_lower_bound``, and its balance is the amount less it (``None``: the
    task store was unreadable, so the balance is unmeasured). A measured burn below the burn required
    to spend the balance by the target is the typed ``credit_expiring_unspent`` reason: at that pace
    credit is lost at renewal. Claude's burn averages exact settled spend since the cycle began.
    A lower bound leaves burn unmeasured.
    """
    cycle = _credit_cycle(_dict(row.get("plan")), model["renewal_anchor"], now)
    renewal = cycle[1] if cycle else None
    result: dict[str, Any] = {
        "account": model["account"], "use": model["use"], "route": model["route"], "unit": model["unit"],
        "amount": model["amount"], "status": "unknown", "pace_reason": "unmeasured", "unmeasured": [],
        "balance": None, "usage_usd": None, "spend_lower_bound": None, "target_at": _iso(renewal) if renewal else None,
        "required_burn_pct_per_hour": None, "burn_pct_per_hour": None, "pace_deficit_pct_per_hour": None,
    }
    reading, credits = _dict(row.get("reading")), _dict(row.get("credits"))
    read_at = _moment(reading.get("read_at"))
    balance = None
    if (model["reading"] == "plan_credits" and reading.get("status") == "fresh" and credits.get("status") == "ok"
            and credits.get("unit") == model["unit"]):
        balance = _number(credits.get("balance"))
    elif model["reading"] == "dispatch_token_estimate" and cycle is not None:
        read_at = now
        if spend is not None:
            result.update(usage_usd=spend[0], spend_lower_bound=spend[1])
            balance = max(0.0, model["amount"] - spend[0])
    if balance is None or balance < 0 or read_at is None:
        result["unmeasured"].append("balance")
    if renewal is None:
        result["unmeasured"].append("target")
    if result["unmeasured"] or balance is None or read_at is None or renewal is None:
        return result
    result["balance"] = balance
    result["meter_read_at"] = _iso(read_at)
    if balance == 0:
        result.update(status="near_cap", pace_reason="credit_used_up")
        return result
    burn = None
    if model["reading"] == "dispatch_token_estimate" and _dict(model["route"]).get("agent") == "claude":
        if cycle is not None and spend is not None and not spend[1]:
            burn = credit_lane.credit_cycle_burn(spend[0], cycle[0], read_at)
    elif readings is not None and result["spend_lower_bound"] is not True:
        burn = readings.credit_burn(pool, balance, read_at, cycle=renewal)
    required = 100.0 / ((renewal - now).total_seconds() / 3600.0)
    result["required_burn_pct_per_hour"] = required
    if burn is None:
        result["unmeasured"].append("burn")
        return result
    burn_pct = 100.0 * max(0.0, burn) / balance
    result.update(status="cool", pace_reason="credit_expiring_unspent" if burn_pct < required else "on_target",
                  burn_pct_per_hour=burn_pct, pace_deficit_pct_per_hour=required - burn_pct)
    return result


def credit_pool_statuses(
    snapshot: Mapping[str, Any], config: Mapping[str, Any] | None, *, now: datetime | None = None,
    readings: PaceReadings | None = None, tasks: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Every enabled credit pool of the pace file, read from the same snapshot as the subscription pools.

    Token-estimate pools read their spend in one pass over ``tasks``, the dispatch task store (the
    process's store when ``None``). An unreadable store leaves their balances unmeasured.
    """
    now = now or _moment(snapshot.get("generated_at")) or datetime.now(UTC)
    rows = {row.get("account"): _dict(row) for provider in snapshot.get("providers") or []
            for row in provider.get("accounts") or [] if isinstance(row, dict)}
    models = {pool: model for pool, model in ((config or {}).get("credit_pools") or {}).items() if model["enabled"]}
    starts: dict[tuple[str, str], date] = {}
    for model in models.values():
        cycle = _credit_cycle(_dict(rows.get(model["account"], {}).get("plan")), model["renewal_anchor"], now)
        if model["reading"] == "dispatch_token_estimate" and cycle is not None:
            route = (model["route"]["agent"], model["route"]["account"])
            starts[route] = cycle[0].date()
    spends: dict[tuple[str, str], tuple[float, bool]] = {}
    if starts:
        try:
            resolved_tasks = default_tasks_dir() if tasks is None else tasks
            spends = _cached_api_credit_cycle_spends(resolved_tasks, starts, now=now)
        except Exception as exc:  # an unreadable store leaves the pools unmeasured, never breaks the pool view
            logging.getLogger(__name__).warning("credit pool spend unreadable: %s", type(exc).__name__)
    return {pool: credit_pool_status(
                pool, model, rows.get(model["account"], {}), now=now, readings=readings,
                spend=spends.get((model["route"]["agent"], model["route"]["account"])) if model["route"] else None)
            for pool, model in models.items()}


def _reset_pool_status(row: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """Read measured capacity and the existing reset-relative pace verdict.

    A pool with headroom is ``cool`` at any pace. When :func:`pace_is_deficit`
    says the pace is outside the on-pace band and empties before reset, and
    that run-out is still ahead, the reason is ``runs_out_before_reset`` and
    ``runs_out_at`` carries the projected time: a fact for planning, not a
    hold on spend, even once that time has passed. ``near_cap``: the measured
    weekly window is at the cap and the pace does not say the remainder lasts.
    A cap reading that lasts to reset is not ``near_cap``. ``cool``:
    the pace lasts, the reading is on pace, or the window is too young for a
    pace. ``unknown``: no reading, no weekly window, or no pace verdict;
    never ``cool``. A used-up
    five-hour (session) window is ``near_cap`` (``session_used_up``) until that
    window resets, whatever the weekly pace says: the provider refuses work then
    (AGY answers 429 for its Claude/GPT quota), and ``resets_at`` is the session reset.
    """
    reading, weekly, pace = row.get("reading") or {}, row.get("weekly") or {}, row.get("pace") or {}
    session = _dict(row.get("session"))

    def verdict(status: str, reason: str | None) -> dict[str, Any]:
        out = {"status": status, "pace_reason": reason, "stale": reading.get("status") == "stale",
               "resets_at": weekly.get("resets_at"), "runs_out_at": None, "runs_out_in_s": None}
        if reason == "session_used_up":
            out["resets_at"] = session.get("resets_at")
        elif (status == "near_cap" or reason == "runs_out_before_reset") and pace.get("status") == "ok":
            out.update(runs_out_at=pace.get("runs_out_at"), runs_out_in_s=pace.get("runs_out_in_s"))
            if (runout := _moment(out["runs_out_at"])) is not None and _moment(reading.get("read_at")) is not None:
                out["runs_out_in_s"] = int((runout - now).total_seconds())
        return out

    if reading.get("status") == "stale":
        return verdict("unknown", "stale_reading")
    if reading.get("status") != "fresh":
        return verdict("unknown", reading.get("reason") or "no_reading")
    session_out = _window_used_up(session)
    if weekly.get("status") != "ok":
        return verdict("near_cap", "session_used_up") if session_out else verdict(
            "unknown", weekly.get("reason") or "no_weekly_window")
    used = _window_used_pct(weekly)
    if used is None:
        return verdict("near_cap", "session_used_up") if session_out else verdict("unknown", "unreadable_reading")
    # Missing pace is not evidence the remainder lasts, so the cap stays near_cap.
    if used == 100 or (used >= _EXHAUSTED_USED_PCT and pace.get("lasts_to_reset") is not True):
        return verdict("near_cap", "weekly_used_up")
    if session_out:
        return verdict("near_cap", "session_used_up")
    if pace.get("status") == "ok" and not _pace_row_readable(pace):
        return verdict("unknown", "unreadable_reading")
    if pace.get("status") != "ok":
        if pace.get("reason") == "too_early_in_window":
            return verdict("cool", "too_early_in_window")
        # The cap check above already skipped a pool whose explicit flag says it
        # lasts. That pool stays cool. Below the cap a rejected pace stays unknown.
        if used >= _EXHAUSTED_USED_PCT and pace.get("lasts_to_reset") is True:
            return verdict("cool", "lasts_to_reset")
        return verdict("unknown", pace.get("reason") or "no_pace")
    if pace.get("lasts_to_reset") is True:
        return verdict("cool", "lasts_to_reset")
    if pace.get("lasts_to_reset") is False:
        deficit = _routing_deficit(pace)
        if deficit is True:
            # A projected run-out that has already passed is still only a projection: the measured
            # window above decides exhaustion, and ``runs_out_in_s`` may be negative.
            return verdict("cool", "runs_out_before_reset")
        if deficit is False:
            return verdict("cool", "on_pace")
    return verdict("unknown", "last_to_reset_unknown")


def account_credit_balance(row: Mapping[str, Any]) -> tuple[float | None, str | None]:
    """Fresh, readable credit balance and unit from an account row, or ``(None, None)``."""
    reading, credits = _dict(row.get("reading")), _dict(row.get("credits"))
    if reading.get("status") != "fresh" or credits.get("status") != "ok":
        return None, None
    balance = _number(credits.get("balance"))
    if balance is None:
        return None, None
    unit = credits.get("unit")
    return max(0.0, balance), unit if isinstance(unit, str) and unit else "credits"


def _recorded_reset(
    plans: Mapping[str, DrainPlan | None] | None, pool: str | None, reset: datetime | None,
) -> datetime | None:
    """The early reset that the pool's plan entry records for the window the meter is in, or ``None``."""
    plan = (plans or {}).get(pool) if pool is not None else None
    return None if plan is None or _binding_problem(plan, reset) is not None else _moment(plan.get("reset_at"))


def _plan_problem(
    plans: Mapping[str, DrainPlan | None], pool: str | None, reset: datetime | None, reason: str,
) -> str | None:
    """Why the pool's plan entry is not used (:data:`PLAN_PROBLEMS`), or ``None`` when nothing is wrong."""
    if pool is None or pool not in plans:
        return None
    plan = plans[pool]
    if plan is None:
        whole = len(plans) >= len(POOL_IDS) and not any(plans.values())
        return "file_unreadable" if whole else "entry_unreadable"
    ended = "other_window" if plan["deadline"] is None else "deadline_passed"
    return _binding_problem(plan, reset) or (ended if reason == "plan_invalid" else None)


def pool_status(
    row: Mapping[str, Any],
    *,
    pool: str | None = None,
    plans: Mapping[str, DrainPlan | None] | None = None,
    now: datetime | None = None,
    model: Mapping[str, Any] | None = None,
    readings: PaceReadings | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Compute one effective usage target and routing verdict for an account.

    ``model`` is the pool's reset model from the pace file (:func:`read_pace_config`). With it
    the target is the model's (``target_model``, ``window_started_at`` and its
    ``window_start_source``); a bound drain plan's deadline still replaces it (``target_source``)
    until an early reset ends that deadline. ``readings`` (the Monitor process's :data:`READINGS`)
    detects an early reset under an unmoved anchor; a reading that has gone stale still tells of it.
    ``pace_deficit_pct_per_hour`` is the required burn minus the current burn: positive means the pool
    is behind its target. The current burn is the use of the last hours (``readings``). Before an hour of it is
    measured the average since the window began still ranks the account, but nothing is forecast from it.
    ``unspent_headroom`` is the pool's forecast (:func:`_forecast`), with ``thresholds`` for its colour.

    Only three things withhold worker spend from a pool: the window is used up
    (``exhausted``), the bound plan entry says ``conserve`` (``near_cap`` with reason
    ``conserve``: the pool is closed until its window resets, #2216), or a Claude pool
    is at or below its ``cto_reserve_pct`` (``near_cap`` with reason ``cto_reserve``:
    the rest belongs to the CTO seat until the reset). Each is ``near_cap``, the one
    status every automatic route refuses. An invalid or stale plan entry reads
    ``spend_allowed`` false and the pool keeps its own target; it closes nothing.
    The dispatcher uses the resulting target for its atomic pacing decision (#3103).
    """
    now = now or datetime.now(UTC)
    reading, weekly, pace = _dict(row.get("reading")), _dict(row.get("weekly")), _dict(row.get("pace"))
    reset = _moment(weekly.get("resets_at"))
    used = _window_used_pct(weekly)
    read_at = _moment(reading.get("read_at"))
    window_start = model_target = start_source = reset_used = burn_now = None
    seen = used is not None and read_at is not None and reading.get("status") in ("fresh", "stale")
    recorded = _recorded_reset(plans, pool, reset)
    observed = False
    if reset is not None and reset > now:
        window = (timedelta(hours=model["window_hours"]) if model is not None
                  else timedelta(minutes=weekly.get("window_minutes") or _WEEKLY_MINUTES))
        if model is not None:
            window_start = reset - window
            start_source = "meter" if model["reset_model"] == "rolling" else "anchor_fallback"
        if readings is not None and pool is not None and seen and used is not None and read_at is not None:
            # Any pool — fixed anchor, rolling or unmodeled — can reset to zero without moving its reset date.
            observed_start, observed_source, observed_used = readings.window_start(
                pool, used, reset, read_at, window, recorded,
            )
            observed = True
            if observed_source == "early_reset" or (model is not None and model["reset_model"] == "fixed_anchor"):
                window_start, start_source, reset_used = observed_start, observed_source, observed_used
        if model is not None and window_start is not None:
            model_target = _model_target(model, reset, window_start, now)
    if readings is not None and pool is not None and seen and reset is not None and used is not None and read_at is not None:
        if not observed:
            readings.observe(pool, used, reset, read_at)
        burn_now = readings.recent_burn(pool, used, reset, read_at, window_start if window_start == recorded else None)
    target, target_reason, conserve, reserve, drain_deadline = _pool_target(
        pool, reset, plans or {}, now, model_target, window_start if start_source == "early_reset" else None)
    credit_balance, _credit_unit = account_credit_balance(row)
    # Readers use spend_down to select credit-only admission. A depleted balance
    # with a measured week left must take the ordinary path, including plan holds.
    spend_down = bool(model and model.get("spend_down"))
    credit_used_up = spend_down and credit_balance == 0
    if credit_used_up and weekly.get("status") == "ok" and used is not None and used < 100:
        spend_down = False
    if spend_down:
        conserve = False
    # The window a readable plan entry is bound to, shown beside the meter's own reset
    # (``weekly_resets_at``) so a stale binding names both moments (#2393).
    plan = (plans or {}).get(pool) if pool is not None else None
    plan_reset = _moment(plan["window_resets_at"]) if plan is not None else None
    # After an early reset the meter's own pace still covers the whole anchor window, so this window's
    # schedule, burn and run-out are computed here from the level the meter showed at the reset.
    early = start_source == "early_reset" and window_start is not None and reset_used is not None
    targeted = early or target_reason == "plan" or (target is not None and target != reset)
    own_target = model_target or reset
    target_source = (None if target is None else "plan" if target_reason == "plan" and target != own_target
                     else "model" if model_target is not None else "reset")
    result = _reset_pool_status(row, now)
    result.update(
        target_model=model["reset_model"] if model is not None else None,
        route=dict(model["route"]) if model is not None else None,
        window_started_at=_iso(window_start) if window_start is not None else None,
        window_start_source=start_source, target_source=target_source, pace_deficit_pct_per_hour=None,
    )
    result.update(
        meter_read_at=_iso(read_at) if read_at is not None else None,
        weekly_resets_at=weekly.get("resets_at"), target_at=target.isoformat().replace("+00:00", "Z") if target else None,
        # Full precision: the binding compares to the second (or finer), so a shown or exported
        # value must never round two different resets to the same instant.
        plan_window_resets_at=(plan_reset.astimezone(UTC).isoformat().replace("+00:00", "Z")
                               if plan_reset is not None else None),
        drain_deadline_at=_iso(drain_deadline) if drain_deadline is not None else None,
        used_pct_exact=used,  # the shown ``used_pct`` is rounded: too coarse for a limit
        target_reason=target_reason, target_verdict="unknown", conserve=conserve, cto_reserve_pct=reserve,
        owner_reserve_pct=model.get("owner_reserve_pct") if model is not None else None,
        spend_down=spend_down, credit_balance=credit_balance, credit_used_up=credit_used_up,
        reserved_for_reviews=bool(model.get("reserved_for_reviews", False)) if model is not None else pool_pace.is_review_reserved(pool),
        headroom_source="credits" if spend_down else "plan",
        spend_allowed=False, required_burn_pct_per_hour=None, projected_left_at_target_pct=None,
        burn_pct_per_hour=None, target_used_pct=None, headroom_pct=None,
        plan_problem=_plan_problem(plans or {}, pool, reset, target_reason),
        unspent_headroom=_forecast(reading, weekly, burn_now, drain_deadline, thresholds, now),
    )
    if not row:
        result["pace_reason"] = "no_account_row"
    if reading.get("status") == "fresh":
        if not targeted:
            if pace.get("status") == "ok":
                result.update(target_used_pct=pace.get("expected_used_pct"), headroom_pct=pace.get("headroom_pct"))
        elif (reset is not None and target is not None and target > now
              and used is not None and read_at is not None and read_at < target
              and (early or burn_now is not None or pace.get("status") == "ok")):
            meter_start = reset - timedelta(minutes=weekly.get("window_minutes") or _WEEKLY_MINUTES)
            start = window_start if window_start is not None else meter_start
            base_used = reset_used if early and reset_used is not None else 0.0
            elapsed_s = (read_at - start).total_seconds()
            target_window_s = (target - start).total_seconds()
            if elapsed_s >= 0 and target_window_s > 0:
                # The schedule spends what the window started with (all of it, or what an early reset left).
                expected = min(100.0, base_used + (100.0 - base_used) * elapsed_s / target_window_s)
                result.update(target_used_pct=round(expected, 1), headroom_pct=round(expected - used, 1))
                if early and target < reset:
                    # The weekly display needs the same starting balance as the routing schedule.
                    weekly_s = (reset - start).total_seconds()
                    result["weekly_expected_used_pct"] = round(base_used + (100.0 - base_used) * elapsed_s / weekly_s, 1)
    if spend_down:
        if reading.get("status") != "fresh":
            return result
        if result["pace_reason"] == "session_used_up":
            result["target_verdict"] = "exhausted"
            return result
        if reset is not None and target is not None and target > now and used is not None:
            left = max(0.0, 100.0 - used)
            seconds_left = (target - now).total_seconds()
            result["required_burn_pct_per_hour"] = left * 3600.0 / seconds_left
            if read_at is not None and read_at < target and burn_now is not None:
                result.update(burn_pct_per_hour=burn_now, projected_left_at_target_pct=max(
                    0.0, left - burn_now * (target - read_at).total_seconds() / 3600.0))
            elif read_at is not None and read_at < target and pace.get("status") == "ok":
                window_minutes = weekly.get("window_minutes")
                sampled = compute_usage_pace(used, reset.isoformat(), window_minutes=window_minutes, now=read_at)
                sampled_burn = _number(sampled["burn_pct_per_hour"]) if sampled is not None and pace_is_visible(sampled) else None
                if sampled_burn is not None:
                    burn = sampled_burn
                    runout_at = _moment(pace.get("runs_out_at"))
                    if runout_at is not None and runout_at > read_at:
                        burn = left * 3600.0 / (runout_at - read_at).total_seconds()
                    projected_left = max(0.0, left - burn * (target - read_at).total_seconds() / 3600.0)
                    result.update(projected_left_at_target_pct=projected_left, burn_pct_per_hour=burn)
        if credit_balance is None:
            result.update(
                status="unknown", pace_reason="unmeasured", target_verdict="unknown",
                spend_allowed=False, pace_deficit_pct_per_hour=None, runs_out_at=None, runs_out_in_s=None,
            )
        elif credit_balance <= 0:
            result.update(
                status="near_cap", pace_reason="credit_used_up", target_verdict="exhausted",
                spend_allowed=False, pace_deficit_pct_per_hour=None, runs_out_at=None, runs_out_in_s=None,
            )
        else:
            result.update(
                status="cool", pace_reason="spend_down", target_verdict="behind",
                spend_allowed=target_reason in {"reset", "plan"},
                pace_deficit_pct_per_hour=None, runs_out_at=None, runs_out_in_s=None,
            )
        return result
    if result["status"] == "near_cap":
        result["target_verdict"] = "exhausted"
        return result
    if conserve:
        # The bound plan closes this pool until its window resets, whatever it has left (#2216):
        # ``near_cap`` is the one status every automatic route already refuses.
        result.update(status="near_cap", pace_reason="conserve", runs_out_at=None, runs_out_in_s=None)
        return result
    if result["status"] == "cool" and reset is None and used == 0:
        # An unused week has no target yet, and nothing of it is spent.
        result["spend_allowed"] = target_reason in {"reset", "plan"}
        return result
    if result["status"] == "unknown" or reset is None or target is None or target <= now or used is None:
        return result

    left = 100.0 - used
    if credit_lane.reserve_held(left, reserve):
        # The CTO seat's share: workers stop here; the launcher never reads this verdict.
        result.update(status="near_cap", pace_reason="cto_reserve", target_verdict="exhausted",
                      resets_at=weekly.get("resets_at"), runs_out_at=None, runs_out_in_s=None)
        return result
    seconds_left = (target - now).total_seconds()
    result["required_burn_pct_per_hour"] = left * 3600.0 / seconds_left
    may_spend = left > 100.0 - _EXHAUSTED_USED_PCT and not conserve
    result["spend_allowed"] = may_spend and target_reason in {"reset", "plan"}
    if read_at is None or read_at >= target:
        return result
    if readings is not None and burn_now is None:
        result.update(pace_reason="too_early_in_window", runs_out_at=None, runs_out_in_s=None)
    if burn_now is None and pace.get("status") != "ok":
        return result

    window_minutes = weekly.get("window_minutes")
    meter_start = reset - timedelta(minutes=window_minutes or _WEEKLY_MINUTES)
    base_used = reset_used if early and reset_used is not None else 0.0
    if burn_now is not None:
        burn, runout_at = burn_now, None
    elif early and window_start is not None and reset_used is not None:
        # Since an early reset the burn is the rise above the level the meter showed at it, and the
        # run-out follows from that burn. At the reset reading itself no time has passed, so the
        # current burn is not yet measured.
        if read_at <= window_start:
            return result
        burn = max(0.0, used - reset_used) * 3600.0 / (read_at - window_start).total_seconds()
        runout_at = None
    else:
        sampled = compute_usage_pace(used, reset.isoformat(), window_minutes=window_minutes, now=read_at)
        if sampled is None or not pace_is_visible(sampled):
            return result
        sampled_burn = _number(sampled["burn_pct_per_hour"])
        if sampled_burn is None:
            return result
        burn = sampled_burn
        runout_at = _moment(pace.get("runs_out_at"))
    if runout_at is not None and runout_at > read_at:
        burn = left * 3600.0 / (runout_at - read_at).total_seconds()
    elif burn > 0:
        runout_at = _after(read_at, left * 3600.0 / burn)
    projected_left = max(0.0, left - burn * (target - read_at).total_seconds() / 3600.0)
    result.update(projected_left_at_target_pct=projected_left, burn_pct_per_hour=burn,
                  pace_deficit_pct_per_hour=result["required_burn_pct_per_hour"] - burn)

    behind = projected_left > _MIN_PROJECTED_UNSPENT_PCT
    result["target_verdict"] = "behind" if behind else "on_target"
    if targeted:
        start = window_start if window_start is not None else meter_start
        elapsed_s = (read_at - start).total_seconds()
        if burn_now is None and (readings is not None or (early and elapsed_s < _EARLY_RESET_SETTLE_S)):
            # The dispatcher may rank by this burn, but it forecasts no run-out yet.
            result.update(pace_reason="too_early_in_window", runs_out_at=None, runs_out_in_s=None)
        elif runout_at is not None and (target - runout_at).total_seconds() > _EARLY_RUNOUT_TOLERANCE_S:
            result.update(pace_reason="runs_out_before_target", runs_out_at=_iso(runout_at),
                          runs_out_in_s=int((runout_at - now).total_seconds()))
        else:
            result.update(pace_reason="behind_target" if behind else "on_target", runs_out_at=None, runs_out_in_s=None)
    elif burn_now is not None:
        early_end = runout_at is not None and (target - runout_at).total_seconds() > _EARLY_RUNOUT_TOLERANCE_S
        result.update(pace_reason="runs_out_before_reset" if early_end else "lasts_to_reset",
                      runs_out_at=_iso(runout_at) if early_end and runout_at is not None else None,
                      runs_out_in_s=int((runout_at - now).total_seconds()) if early_end and runout_at is not None else None)
    return result


def pool_statuses(
    snapshot: Mapping[str, Any],
    *,
    plans: Mapping[str, DrainPlan | None] | None = None,
    now: datetime | None = None,
    config: Mapping[str, Any] | None = None,
    readings: PaceReadings | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate every pool against the same meter snapshot, plan file, pace file and clock.

    ``config`` is the validated pace file; without it every pool keeps its meter reset.
    """
    now = now or _moment(snapshot.get("generated_at")) or datetime.now(UTC)
    plans = read_drain_plans() if plans is None else plans
    models = (config or {}).get("subscription_pools") or {}
    pool_ids = active_pool_ids()
    if AGY_B_ACCOUNT[0] not in pool_ids:
        # One AGY account: its pools keep their meter reset and carry no route, as before accounts existed.
        models = {pool: model for pool, model in models.items() if _dict(model.get("route")).get("agent") != "agy"}
    rows = {row.get("account"): row for provider in snapshot.get("providers") or [] for row in provider.get("accounts") or []}
    thresholds = _headroom_thresholds((config or {}).get("unspent_headroom"))
    statuses = {pool: pool_status(_dict(rows.get(account)), pool=pool, plans=plans, now=now, model=models.get(pool),
                                  readings=readings, thresholds=thresholds)
                for account, pool in pool_ids.items()}
    pool_pace.apply_local_overrides(statuses, now)
    _judge_pools(statuses, now)
    return statuses


# How long an announced reset that has not come yet still counts.
ANNOUNCED_RESET_GRACE = timedelta(hours=5)  # not-a-parameter: owner rule (#2982)


def _judge_pools(statuses: dict[str, dict[str, Any]], now: datetime) -> None:
    """Write the one verdict (:func:`pool_pace.account_verdict`) into every pool's status."""
    fallbacks = pool_pace.fallback_siblings(statuses, now)
    for pool, state in statuses.items():
        has_fb = fallbacks.get(pool, False)
        reserved = pool_pace.is_review_reserved(pool, state)
        uh = _dict(state.get("unspent_headroom"))
        read_at = state.get("meter_read_at")
        reading_status = "stale" if state.get("stale") else ("fresh" if read_at else "unknown")
        v = pool_pace.account_verdict(
            state,
            now,
            pool=pool,
            has_fallback=has_fb,
            reserved_for_reviews=reserved,
            burn_pct_per_hour=uh.get("burn_pct_per_hour"),
            use_row_burn=False,
            read_at=read_at,
            reading_status=reading_status,
            deadline_at=state.get("drain_deadline_at"),
        )
        state.update(
            has_fallback=has_fb,
            reserved_for_reviews=reserved,
            burn_3h_pct_per_hour=v["burn_pct_per_hour"],
            verdict=v["verdict"],
            verdict_label=v["verdict_label"],
            projected_expire_pct=v["projected_expire_pct"],
            held_by_line=v["held_by_line"],
            line_starts_at=v["line_starts_at"],
            full_speed=v["full_speed"],
            required_burn_weekly_pct_per_hour=v["required_burn_pct_per_hour"],
        )


def announced_codex_reset(batch_state: Path, now: datetime) -> datetime | None:
    """The reset that Codex announced for all its accounts (``cto/codex-reset.json``, written by the CTO seat).

    It counts from ``seen_at`` until five hours after ``scheduled_for``. A missing or damaged file is no announcement.
    """
    try:
        raw = _dict(json_depth.loads((batch_state / "cto" / "codex-reset.json").read_text(encoding="utf-8"), max_depth=8))  # not-a-parameter: one flat object
    except (OSError, ValueError, RecursionError):
        return None
    scheduled, seen = _moment(raw.get("scheduled_for")), _moment(raw.get("seen_at"))
    if scheduled is None or seen is None or not seen <= now < scheduled + ANNOUNCED_RESET_GRACE:
        return None
    return scheduled


def with_announced_reset(
    states: Mapping[str, Mapping[str, Any]], snapshot: Mapping[str, Any], end: datetime | None,
    *, config: Mapping[str, Any] | None, now: datetime,
) -> dict[str, dict[str, Any]]:
    """The pools' statuses for the pages, with the week of the Codex pools ending at the announced reset (``end``).

    The announced moment takes the place of the meter's later reset in the forecast, the even line and the verdict.
    Only pages call this: account choice and routing keep the statuses of :func:`pool_statuses`.
    """
    shown = {pool: dict(state) for pool, state in states.items()}
    if end is None:
        return shown
    rows = {row.get("account"): row for provider in snapshot.get("providers") or [] for row in provider.get("accounts") or []}
    accounts = {pool: account for account, pool in active_pool_ids().items()}
    for pool, state in shown.items():
        reset, began = _moment(state.get("weekly_resets_at")), _moment(state.get("window_started_at"))
        if not pool.startswith("codex:") or reset is None or not max(now, end) < reset:
            continue
        if began is not None and began > end - timedelta(hours=1):  # not-a-parameter: the announced reset has happened
            continue
        state["announced_reset_at"] = _iso(end)
        row = _dict(rows.get(accounts.get(pool)))
        burn = _number(_dict(state.get("unspent_headroom")).get("burn_pct_per_hour")) if end > now else None
        forecast = _forecast(_dict(row.get("reading")), _dict(row.get("weekly")), burn, end,
                             _headroom_thresholds((config or {}).get("unspent_headroom")), now)
        if end <= now:  # the week is over and the new one is not on the meter: no pace until then
            if forecast["reason"] == "recent_use_unknown":
                forecast = _headroom("unknown", "reset_passed", resets=(end - now).total_seconds())
            state.update(target_used_pct=None, required_burn_pct_per_hour=None, unspent_headroom=forecast)
            continue
        # After an early reset the level at which this window began is not in the status: no even line then.
        start = None if state.get("window_start_source") == "early_reset" else began
        state.update(
            drain_deadline_at=_iso(end), target_at=_iso(end), target_source="plan",
            target_used_pct=round(100.0 * ((now - start) / (end - start)), 1) if start is not None and start < now else None,
            unspent_headroom=public_forecast({**forecast, "ends_with": "reset"}),
        )
    _judge_pools(shown, now)
    return shown


class PoolPaceCollector:
    """Prometheus collector: each pool's :func:`pool_status`, read from the snapshot at scrape time.

    ``monitor_subscription_pool_status{pool,status}`` is 1 for the pool's current status and 0 for the
    others. ``monitor_subscription_pool_target_verdict{pool,verdict}`` is one-hot as well. A
    reader failure reports every pool unknown. Numeric metrics appear only when measured.
    ``monitor_subscription_pool_pace_deficit_pct_per_hour`` above zero is a pool behind pace.
    ``monitor_subscription_pool_target_reason{reason="plan_stale"|"plan_invalid"}`` at 1 is a drain
    plan entry that no longer steers the pool (the alert input, #2393); its
    ``plan_window_resets_timestamp_seconds`` (a readable entry's bound reset) and
    ``meter_resets_timestamp_seconds`` (the meter's reset) name the mismatch.
    Each enabled credit pool of the pace file reports ``monitor_credit_pool_unmeasured{pool,what}``
    (1 while its balance, renewal date or burn is not measured: the alert input) and, when
    measured, ``monitor_credit_pool_pace_deficit_pct_per_hour``. ``tasks`` names the dispatch task
    store the credit pools read (the Monitor context's), the same store as the routing budget.
    """

    def __init__(
        self,
        snapshot: Callable[[], Mapping[str, Any]] | None = None,
        config: Callable[[], Mapping[str, Any] | None] | None = None,
        readings: PaceReadings | None = None,
        tasks: Path | None = None,
    ) -> None:
        self._snapshot = snapshot or subscriptions_snapshot
        self._config = config or pace_config_or_none
        self._readings = READINGS if readings is None else readings
        self._tasks = tasks

    def describe(self) -> list[Any]:
        return []  # collected at scrape time only, never at registration

    def collect(self) -> Any:
        config = self._config()
        try:
            snapshot = self._snapshot()
            pools = pool_statuses(snapshot, config=config, readings=self._readings)
            credit_pools = credit_pool_statuses(snapshot, config, readings=self._readings,
                                                tasks=self._tasks)
        except Exception:
            pools = pool_statuses({})
            credit_pools = credit_pool_statuses({}, config, tasks=self._tasks)
        prefix = "monitor_subscription_pool_"
        status = GaugeMetricFamily(prefix + "status", "1 for the pool's routing status.", labels=("pool", "status"))
        target_verdict = GaugeMetricFamily(prefix + "target_verdict", "1 for the pool's target verdict.",
                                           labels=("pool", "verdict"))
        target_reason = GaugeMetricFamily(prefix + "target_reason", "1 for the pool's effective target reason.",
                                          labels=("pool", "reason"))
        target_at = GaugeMetricFamily(prefix + "target_timestamp_seconds", "Effective usage target, in Unix seconds.",
                                      labels=("pool",))
        spend = GaugeMetricFamily(prefix + "spend_allowed", "1 when the target permits a spend prompt.",
                                  labels=("pool",))
        meter_reset = GaugeMetricFamily(prefix + "meter_resets_timestamp_seconds",
                                        "The meter's weekly reset, in Unix seconds.", labels=("pool",))
        plan_reset = GaugeMetricFamily(prefix + "plan_window_resets_timestamp_seconds",
                                       "The reset a readable drain plan entry is bound to, in Unix seconds.",
                                       labels=("pool",))
        numbers = {
            "runs_out_in_s": GaugeMetricFamily(
                prefix + "runs_out_seconds", "Seconds to an early projected run-out or measured exhaustion.",
                labels=("pool",),
            ),
            "required_burn_pct_per_hour": GaugeMetricFamily(
                prefix + "required_burn_pct_per_hour", "Percentage points per hour required to reach the target.",
                labels=("pool",),
            ),
            "projected_left_at_target_pct": GaugeMetricFamily(
                prefix + "projected_left_at_target_pct", "Percentage points projected unspent at the target.",
                labels=("pool",),
            ),
            "pace_deficit_pct_per_hour": GaugeMetricFamily(
                prefix + "pace_deficit_pct_per_hour",
                "Required minus current burn, in percentage points per hour; above 0 is behind pace.",
                labels=("pool",),
            ),
        }
        unmeasured = GaugeMetricFamily("monitor_credit_pool_unmeasured",
                                       "1 while the credit pool's balance, renewal date or burn is not measured.",
                                       labels=("pool", "what"))
        credit_deficit = GaugeMetricFamily(
            "monitor_credit_pool_pace_deficit_pct_per_hour",
            "Required minus current burn, in percent of the remaining balance per hour; above 0 is behind pace.",
            labels=("pool",))
        for pool, verdict in credit_pools.items():
            for what in CREDIT_UNMEASURED:
                unmeasured.add_metric((pool, what), float(what in verdict["unmeasured"]))
            if (value := _number(verdict.get("pace_deficit_pct_per_hour"))) is not None:
                credit_deficit.add_metric((pool,), value)
        for pool, verdict in pools.items():
            for name in POOL_STATUSES:
                status.add_metric((pool, name), 1.0 if verdict["status"] == name else 0.0)
            for name in POOL_TARGET_VERDICTS:
                target_verdict.add_metric((pool, name), float(verdict["target_verdict"] == name))
            for name in POOL_TARGET_REASONS:
                target_reason.add_metric((pool, name), float(verdict["target_reason"] == name))
            if (target := _moment(verdict["target_at"])) is not None:
                target_at.add_metric((pool,), target.timestamp())
            spend.add_metric((pool,), float(verdict["spend_allowed"]))
            for key, gauge in (("weekly_resets_at", meter_reset), ("plan_window_resets_at", plan_reset)):
                if (moment := _moment(verdict.get(key))) is not None:
                    gauge.add_metric((pool,), moment.timestamp())
            for key, gauge in numbers.items():
                if (value := _number(verdict.get(key))) is not None:
                    gauge.add_metric((pool,), value)
        yield status
        yield target_verdict
        yield target_reason
        yield target_at
        yield spend
        yield meter_reset
        yield plan_reset
        yield from numbers.values()
        yield unmeasured
        yield credit_deficit
        try:
            from lu_machinery.fleet.account_watch import prometheus_metrics  # noqa: PLC0415  # lazy-ok: import cycle

            yield from prometheus_metrics()
        except Exception:
            logging.getLogger(__name__).debug("account watch metrics unavailable", exc_info=True)


# --- console ------------------------------------------------------------------------------------------


def _span(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "unknown"
    s = abs(int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def _when(iso: Any, seconds: Any) -> str:
    if not iso:
        return "unknown"
    stamp = str(iso)[:16].replace("T", " ") + "Z"
    if not isinstance(seconds, (int, float)):
        return stamp
    return f"in {_span(seconds)} ({stamp})" if seconds > 0 else f"passed {_span(seconds)} ago ({stamp})"


def _window_text(window: Mapping[str, Any], *, with_reset: bool = True) -> str:
    status = window.get("status")
    if status == "none":
        return "none"
    if status != "ok":
        return "not reported" if window.get("reason") == "not_reported" else f"unknown ({window.get('reason')})"
    usage = f"{window['left_pct']:g}% left ({window['used_pct']:g}% used)"
    if not with_reset:
        return usage
    reset = _when(window["resets_at"], window["resets_in_s"]) if window["resets_at"] else "not reported"
    return f"{usage}, resets {reset}"


def _pace_text(pace: Mapping[str, Any]) -> str:
    if pace.get("status") != "ok":
        return f"unknown ({pace.get('reason')})"
    headroom = pace["headroom_pct"]
    head = "on pace" if pace["state"] == "on_pace" else (
        f"{headroom:g} pp headroom" if headroom > 0 else f"{-headroom:g} pp deficit")
    if pace["lasts_to_reset"] is True:
        return f"{head}, lasts to reset"
    if pace["lasts_to_reset"] is False:
        seconds = pace["runs_out_in_s"]
        if isinstance(seconds, int) and seconds <= 0:
            return f"{head}, ran out {_span(seconds)} ago ({str(pace['runs_out_at'])[:16].replace('T', ' ')}Z)"
        return f"{head}, runs out {_when(pace['runs_out_at'], seconds)}"
    return f"{head}, last-to-reset unknown"


def _plan_text(plan: Mapping[str, Any]) -> str:
    name = plan.get("name") or "plan unknown"
    if plan.get("status") != "ok":
        return f"{name}; renewal unknown ({plan.get('reason')})"
    if plan.get("cancelled"):
        if not plan.get("ends_on"):
            return f"{name}; cancelled, end date not configured"
        return f"{name}; {'ENDED' if plan['ended'] else 'cancelled, ends'} {plan['ends_on']} ({plan['days_to_end']} d)"
    if plan.get("next_renewal_on"):
        return f"{name}; renews {plan['next_renewal_on']} (in {plan['days_to_renewal']} d)"
    return f"{name}; renewal not configured"


def _banked_text(banked: Mapping[str, Any]) -> str:
    if banked.get("status") != "ok":
        return f"unknown ({banked.get('reason')})"
    parts = [f"{item['count']}x {item.get('kind') or 'reset'}"
             + (f" expires {str(item['expires_on'])[:10]}" if item.get("expires_on") else "")
             + (" (EXPIRED)" if item.get("expired") else "") for item in banked["items"]]
    return f"{banked['count']} available ({banked['source']})" + (f": {'; '.join(parts)}" if parts else "")


def render_text(snapshot: Mapping[str, Any]) -> str:
    """The snapshot as a console table: one block per account, grouped by provider."""
    sources = snapshot["sources"]
    lines = [f"Subscriptions at {snapshot['generated_at']} (times UTC; STALE after {snapshot['stale_after_s'] // 60} min)",
             f"usage cache: {sources['usage_cache']['status']}; plan facts: "
             + (sources["plan_facts"]["status"] if sources["plan_facts"]["reason"] is None
                else f"unknown ({sources['plan_facts']['reason']})")]
    if any(row["reading"].get("reason") == NO_MONITOR_READING
           for provider in snapshot["providers"] for row in provider["accounts"]):
        lines.append("The Claude readings live only in the Monitor API process; this process has none.")
    for provider in snapshot["providers"]:
        lines.append("")
        lines.append(f"== {provider['label']} ==")
        for row in provider["accounts"]:
            reading = row["reading"]
            state = reading["status"].upper() if reading["status"] != "fresh" else "fresh"
            read = f"{state}, read {_span(reading['age_s'])} ago" if reading["read_at"] else f"{state} ({reading['reason']})"
            if reading.get("last_refresh_error"):
                read += f"; last refresh failed {reading['last_refresh_error']['at']}"
            lines.append(f"{row['account']}  [{read}]")
            weekly = row["weekly"]
            resets = (_when(weekly["resets_at"], weekly["resets_in_s"]) if weekly.get("status") == "ok" and weekly["resets_at"]
                      else "not reported" if weekly.get("status") == "ok" else f"unknown ({weekly.get('reason')})")
            fields = [("Resets", resets), ("Weekly", _window_text(weekly, with_reset=False)), ("Pace", _pace_text(row["pace"])),
                      ("5-hour", _window_text(row["session"]))]
            fields += [(w.get("label") or "window", _window_text(w)) for w in row["extra_windows"]]
            fields += [(item["label"], item["value"]) for item in row["breakdown"]]
            credits = row["credits"]
            fields.append(("Credits", f"{credits['balance']:,.1f}"
                           + (f" (renew {credits['renews_on']} with the plan)" if credits.get("renews_on") else "")
                           if credits.get("status") == "ok"
                           else "none" if credits.get("status") == "none" else f"unknown ({credits.get('reason')})"))
            fields += [("Plan", _plan_text(row["plan"])), ("Banked", _banked_text(row["banked_resets"]))]
            if row.get("note"):
                fields.append(("Note", row["note"]))
            lines += [f"  {name:<12} {value}" for name, value in fields]
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog="python -m lu_machinery.api.subscriptions",
        description=(
            "Print every subscription account's weekly usage, pace (headroom or deficit), 5-hour window,\n"
            "scoped windows, credits, banked resets and plan renewal, grouped by provider.\n"
            "Use it on the host console when the machinery home page is not reachable; it never calls\n"
            "the HTTP API, CodexBar or a provider, so Claude (read only inside the Monitor API) shows unknown."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.api.subscriptions\n"
            "  .venv/bin/python -m lu_machinery.api.subscriptions --json\n"
            "\n"
            "Inputs (read-only):\n"
            "  ~/.cache/lu-usage/codexbar.json, the usage cache (override: LU_USAGE_CACHE_FILE)\n"
            "  ~/.config/machinery/subscription_ends.json, the plan facts (override: LU_SUBSCRIPTION_ENDS_FILE)\n"
            "\n"
            "Outputs: the table, or with --json the underlying usage snapshot, on stdout.\n"
            "Writes no file and changes no state.\n"
            "\n"
            "Exit codes: 0 printed (missing values print as unknown); 2 bad arguments.\n"
            "\n"
            "Related: GET /api/runtime/subscriptions, the machinery home page (/), Refs #100."
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    parser.add_argument("--json", action="store_true", help="print the usage snapshot as JSON instead of a table")
    args = parser.parse_args(argv)
    snapshot = subscriptions_snapshot()
    sys.stdout.write(json.dumps(snapshot, indent=1) + "\n" if args.json else render_text(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
