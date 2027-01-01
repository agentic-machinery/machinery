"""Read-only account figures for the Monitor's AI Accounts page."""

from __future__ import annotations

import asyncio
import http.client
import math
import os
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any, Literal, TypedDict, cast
from urllib.parse import urlencode
from urllib.request import HTTPErrorProcessor, ProxyHandler, Request, build_opener

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.fleet import prepaid_status
from lu_machinery.fleet.prepaid_status import gemini_api_credit_estimates

from . import panel_values, state_router, subscriptions
from .monitor_context import MonitorContext, get_ctx
from .runtime_router import _WINDOW_LABELS
from .state_helpers import (
    SWR_DORMANT_READ_WAIT_S,
    cache_get_or_compute_async,
    cache_get_or_refresh,
    ctx_scoped_ttl_key,
    schedule_cache_refresh,
)
from .subscription_usage import compute_usage_pace, get_api_accounts_snapshot, pace_is_visible

router = APIRouter()
_ORIG_GEMINI_API_CREDIT_ESTIMATES = gemini_api_credit_estimates
_ORIG_ITER_TASK_RECORD_STATS = prepaid_status.iter_task_record_stats
_SCHEMA = "ai-accounts.v1"
_LOCAL_TTL_S = 30.0
_REPORT_TTL_S = 300.0
_REPORT_DEADLINE_S = 4.0
_REPORTING_FILE_ENV = "LU_AI_ACCOUNTS_REPORTING_FILE"
_REPORTING_FILE_LIMIT = 32_768
_REPORT_BODY_LIMIT = 1_000_000
_COST_PROVIDERS = frozenset({"claude", "codex"})

Source = Literal["provider", "estimate", "unknown"]


class Figure(TypedDict):
    value: int | float | str | None
    source: Source
    age_s: float | None


class UnreadableReport(ValueError):
    """The report cannot establish a figure."""


class _ReportResponse(HTTPErrorProcessor):
    """Return HTTP errors and redirects to the reader without following them."""

    def http_response(self, request: Any, response: Any) -> Any:
        return response

    https_response = http_response


def _figure(value: int | float | str | None, source: Source = "unknown", observed_at: object = None) -> Figure:
    age_s = panel_values.observation_age_s(observed_at)
    if value is None or age_s is None:
        return {"value": None, "source": "unknown", "age_s": None}
    return {"value": value, "source": source, "age_s": round(age_s, 1)}


def _nonnegative(value: object) -> int | float | None:
    number = panel_values.number(value)
    return number if number is not None and number >= 0 else None


def _window(window: dict[str, Any], read_at: object, label: str, now: datetime) -> dict[str, Any]:
    reset = panel_values.timestamp(window.get("resets_at"))
    reset_at = panel_values.parse_iso_datetime(reset) if reset and "T" in reset else None
    left = _nonnegative(window.get("left_pct"))
    if window.get("status") != "ok" or (reset_at is not None and reset_at <= now):
        left = None
    return {
        "window": label,
        "quota_left_pct": _figure(left if left is not None and left <= 100 else None, "provider", read_at),
        "resets_at": _figure(reset if reset_at and reset_at > now else None, "provider", read_at),
    }


def _pool_forecast(pool_state: Mapping[str, Any] | None) -> dict[str, Any]:
    """The pool verdict's own forecast: this page computes none."""
    state = panel_values.mapping(pool_state)
    return subscriptions.public_forecast(state.get("unspent_headroom") or {"reason": "no_reading"})


def _subscription_rows(
    account_rows: dict[str, dict[str, Any]], active_pools: dict[str, str], now: datetime,
    pool_states: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    result = []
    for name, pool in active_pools.items():
        row = account_rows.get(name, {})
        if panel_values.mapping(row.get("plan")).get("ended") is True:
            continue
        read = panel_values.mapping(row.get("reading"))
        read_at = read.get("read_at") if read.get("status") == "fresh" else None
        windows = [_window(panel_values.mapping(row.get("weekly")), read_at, "Weekly", now)]
        session = panel_values.mapping(row.get("session"))
        if session.get("status") == "ok":
            windows.append(_window(session, read_at, "Session", now))
        for window in panel_values.rows(row.get("extra_windows"), 20):
            label = panel_values.choice(window.get("label"), _WINDOW_LABELS)
            if label:
                windows.append(_window(window, read_at, label, now))
        result.append({"id": pool, "account": name, "windows": windows,
                       "unspent_headroom": _pool_forecast(pool_states.get(pool))})
    return result


def _read_reporting(ctx: MonitorContext) -> tuple[dict[str, Any] | None, str]:
    """Absent access permits estimates. Invalid configured access stays unknown."""
    configured = os.environ.get(_REPORTING_FILE_ENV)
    if configured is None:
        return {}, ""
    path = Path(configured)
    if not path.is_absolute():
        return None, ""
    try:
        if ctx.root is not None and not path.resolve().is_relative_to(ctx.root):
            return {}, ""
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fd = safe_open_below(dir_fd, path.name, os.O_RDONLY)
        finally:
            os.close(dir_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_mode & 0o077:
                return None, ""
            raw = stream.read(_REPORTING_FILE_LIMIT + 1)
        if len(raw) > _REPORTING_FILE_LIMIT:
            return None, ""
        settings = json_depth.loads(raw, max_depth=4)
    except (OSError, RuntimeError, ValueError):
        return None, ""
    if not isinstance(settings, dict):
        return None, ""
    return settings, f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _get_report(
    host: str, path: str, params: dict[str, str], headers: dict[str, str], deadline: float,
) -> dict[str, Any]:
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise UnreadableReport
    # Fixed HTTPS origins, no redirect, proxy or request-URL logging.
    request = Request(f"https://{host}{path}?{urlencode(params)}", headers=headers)
    with build_opener(ProxyHandler({}), _ReportResponse()).open(request, timeout=timeout) as response:
        if response.status != 200:
            raise UnreadableReport
        raw = response.read(_REPORT_BODY_LIMIT + 1)
    if len(raw) > _REPORT_BODY_LIMIT:
        raise UnreadableReport
    result = json_depth.loads(raw, max_depth=16)
    if not isinstance(result, dict):
        raise UnreadableReport
    return result


def _pages(
    host: str, path: str, params: dict[str, str], headers: dict[str, str], *, google: bool = False,
) -> Iterator[dict[str, Any]]:
    deadline = monotonic() + _REPORT_DEADLINE_S
    seen = set()
    for _ in range(8):
        result = _get_report(host, path, params, headers, deadline)
        yield result
        cursor = result.get("nextPageToken" if google else "next_page")
        if google:
            if result.get("executionErrors"):
                raise UnreadableReport
            if cursor is None or cursor == "":
                return
        elif result.get("has_more") is False and cursor is None:
            return
        elif result.get("has_more") is not True:
            raise UnreadableReport
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 4096 or cursor in seen:
            raise UnreadableReport
        seen.add(cursor)
        params = {**params, ("pageToken" if google else "page"): cursor}
    raise UnreadableReport


def _bearer(access: dict[str, Any]) -> dict[str, str]:
    token = access.get("token")
    if not isinstance(token, str) or re.fullmatch(r"[!-~]{1,2048}", token) is None:
        raise UnreadableReport
    return {"Authorization": f"Bearer {token}"}


def _usd(amount: Any, *, minor_units: bool = False) -> Decimal:
    currency = amount.get("currency")
    value = amount.get("amount" if minor_units else "value")
    if currency not in ("USD", "usd"):
        raise UnreadableReport
    if minor_units:
        if not isinstance(value, str) or re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,9})?", value) is None:
            raise UnreadableReport
        return Decimal(value) / 100
    number = _nonnegative(value)
    if number is None:
        raise UnreadableReport
    return Decimal(str(number))


def _list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise UnreadableReport
    return value


def _cost_report(
    provider: str, access: dict[str, Any], since: datetime, now: datetime,
) -> tuple[int | float | None, str | None]:
    headers = _bearer(access)
    key_id = access.get("api_key_id")
    if not isinstance(key_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key_id) is None or since >= now:
        raise UnreadableReport
    costs = []
    if provider == "claude":
        headers.update({"anthropic-version": "2026-10-21", "anthropic-beta": "analytics-usage-cost-2026-08-24"})
        since_hour = since.replace(minute=0, second=0, microsecond=0)
        end_hour = now.replace(minute=0, second=0, microsecond=0)
        if since != since_hour or since_hour >= end_hour:
            raise UnreadableReport
        pages = _pages("api.anthropic.com", "/v1/organizations/analytics/cost", {
            "starting_at": panel_values.isoformat_z(since_hour), "ending_at": panel_values.isoformat_z(end_hour),
            "api_key_ids[]": key_id, "group_by[]": "api_key_id",
        }, headers)
        watermark = None
        for page in pages:
            stamp = panel_values.timestamp(page.get("data_refreshed_at"))
            at = panel_values.parse_iso_datetime(stamp) if stamp and "T" in stamp else None
            if at is None or not since < at <= now or (watermark is not None and watermark != at):
                raise UnreadableReport
            watermark = at
            for row in _list(page.get("data")):
                if row["group"]["api_key_id"] != key_id:
                    raise UnreadableReport
                costs.append(_usd(row["cost"], minor_units=True))
        observed_at = min(end_hour, watermark) if watermark is not None else None
    else:
        pages = _pages("api.openai.com", "/v1/organization/costs", {
            "start_time": str(int(since.timestamp())), "end_time": str(int(now.timestamp())),
            "api_key_ids": key_id, "group_by": "api_key_id", "limit": "32",
        }, headers)
        for page in pages:
            for bucket in _list(page.get("data")):
                for row in _list(bucket["results"]):
                    if row["api_key_id"] != key_id:
                        raise UnreadableReport
                    costs.append(_usd(row["amount"]))
        observed_at = now
    # A key filter that matches no report rows cannot distinguish no usage from a wrong ID.
    if not costs or observed_at is None:
        return None, None
    return _nonnegative(float(sum(costs))), panel_values.isoformat_z(observed_at)


def _google_usage(access: dict[str, Any], now: datetime, *, tokens: bool) -> tuple[int | None, str | None]:
    project = access.get("project")
    if not isinstance(project, str) or re.fullmatch(r"[a-z0-9-]{1,63}", project) is None:
        raise UnreadableReport
    service = "generativelanguage.googleapis.com"
    if tokens:
        tier = access.get("tier")
        if type(tier) is not int or tier not in (1, 2, 3):
            raise UnreadableReport
        tier_suffix = {1: "", 2: "_2", 3: "_3"}[tier]
        query = f'metric.type="{service}/quota/generate_content_paid_tier{tier_suffix}_input_token_count/usage"'
    else:
        query = (f'metric.type="serviceruntime.googleapis.com/api/request_count" '
                 f'AND resource.type="consumed_api" AND resource.labels.service="{service}"')
    # A full 24-hour window ending on an hour boundary, past the documented metric ingest delay.
    end = (now - timedelta(minutes=5)).replace(minute=0, second=0, microsecond=0)
    pages = _pages("monitoring.googleapis.com", f"/v3/projects/{project}/timeSeries", {
        "filter": f'project="{project}" AND {query}',
        "interval.startTime": panel_values.isoformat_z(end - timedelta(days=1)),
        "interval.endTime": panel_values.isoformat_z(end), "view": "FULL",
        "aggregation.alignmentPeriod": "3600s", "aggregation.perSeriesAligner": "ALIGN_SUM",
        "aggregation.crossSeriesReducer": "REDUCE_SUM",
    }, _bearer(access), google=True)
    total = 0
    newest = None
    for page in pages:
        for series in _list(page.get("timeSeries", [])):
            for point in _list(series["points"]):
                value = point["value"]["int64Value"]
                stamp = panel_values.timestamp(point["interval"]["endTime"])
                at = panel_values.parse_iso_datetime(stamp) if stamp and "T" in stamp else None
                if (not isinstance(value, str) or re.fullmatch(r"[0-9]{1,15}", value) is None
                        or at is None or not end - timedelta(days=1) < at <= end):
                    raise UnreadableReport
                total += int(value)
                newest = at if newest is None else max(newest, at)
    # A successful query with no time series does not establish a zero.
    if newest is None or total > 10**15:
        return None, None
    return total, panel_values.isoformat_z(newest)


def _read_or_unknown(read: Callable[[], tuple[int | float | None, str | None]]) -> tuple[int | float | None, str | None]:
    try:
        return read()
    except (OSError, http.client.HTTPException, ValueError, InvalidOperation,
            TypeError, KeyError, AttributeError, RecursionError):
        return None, None


async def _read_report(
    ctx: MonitorContext, revision: str, scope: str, read: Callable[[], tuple[int | float | None, str | None]],
) -> Figure:
    cache_key = ctx_scoped_ttl_key(ctx, _SCHEMA, "report", revision, scope)
    try:
        async with asyncio.timeout(_REPORT_DEADLINE_S):
            value, observed_at = await cache_get_or_compute_async(
                cache_key, _REPORT_TTL_S, partial(_read_or_unknown, read),
            )
    except TimeoutError:
        return _figure(None)
    return _figure(value, "provider", observed_at)


def _credit(
    pool: str, account: str, unit: str | None, *, granted: Figure | None = None,
    spent: Figure | None = None, left: Figure | None = None, expiry: Figure | None = None,
) -> dict[str, Any]:
    return {
        "id": pool, "account": account, "unit": unit,
        "granted": granted or _figure(None), "spent": spent or _figure(None),
        "left": left or _figure(None), "expires_at": expiry or _figure(None),
    }


async def _monthly_credit(
    ctx: MonitorContext, pool: str, data: dict[str, Any], model: dict[str, Any], account: dict[str, Any],
    reporting: dict[str, Any] | None, revision: str, snapshot_at: str, now: datetime,
) -> dict[str, Any]:
    name = data["account"]
    provider = pool.partition(":")[0]
    unit = panel_values.choice(data.get("unit"), subscriptions.CREDIT_UNITS)
    amount = _nonnegative(data.get("amount"))
    expiry = panel_values.timestamp(data.get("target_at"))
    expiry_at = panel_values.parse_iso_datetime(expiry) if expiry and "T" in expiry else None
    expired = expiry_at is not None and expiry_at <= now
    estimated_spend = _nonnegative(data.get("usage_usd"))
    lower_bound = data.get("spend_lower_bound") is True
    pace = data
    reading = panel_values.mapping(account.get("reading"))
    credits = panel_values.mapping(account.get("credits"))
    if model["reading"] == "plan_credits":
        balance = _nonnegative(credits.get("balance")) if (
            reading.get("status") == "fresh" and credits.get("status") == "ok" and credits.get("unit") == unit
        ) else None
        spent = _figure(None)
        left = _figure(balance, "provider", reading.get("read_at"))
    elif provider in _COST_PROVIDERS and unit == "USD" and (reporting is None or pool in reporting):
        # A configured but unreadable report must not masquerade as an estimate.
        access = panel_values.mapping(reporting.get(pool)) if reporting is not None else {}
        cycle = subscriptions._credit_cycle(
            panel_values.mapping(account.get("plan")), model["renewal_anchor"], now,
        )
        spent = _figure(None)
        if cycle and expiry_at == cycle[1] and access:
            spent = await _read_report(ctx, revision, f"{pool}:{cycle[0].isoformat()}",
                                       lambda: _cost_report(provider, access, cycle[0], datetime.now(UTC)))
        charged = _nonnegative(spent["value"])
        left = _figure(None)
        if amount is not None and charged is not None:
            left = {"value": round(max(0, amount - charged), 6), "source": "estimate", "age_s": spent["age_s"]}
        pace = {}
        if provider == "claude" and cycle is not None and charged is not None and spent["age_s"] is not None:
            observed_at = datetime.now(UTC) - timedelta(seconds=spent["age_s"])
            if cycle[0] < observed_at < cycle[1]:
                pace = subscriptions.credit_pool_status(pool, model, account, now=observed_at, spend=(charged, False))
        lower_bound = False
    else:
        # The existing reader returns zero even if every matching task was unpriced.
        # A partial subtotal can be shown if backed by usage, but cannot establish a balance.
        if lower_bound and not estimated_spend:
            estimated_spend = None
        spent = _figure(estimated_spend, "estimate", snapshot_at)
        left = _figure(None if lower_bound else _nonnegative(data.get("balance")), "estimate", snapshot_at)
    row = _credit(pool, name, unit, granted=_figure(amount, "estimate", snapshot_at),
                  spent=_figure(None) if expired else spent, left=_figure(None) if expired else left,
                  expiry=_figure(expiry, "estimate", snapshot_at))
    if model["reading"] == "plan_credits":
        row["kind"] = "plan_credits"
    if lower_bound and not expired and spent["value"] is not None:
        row["spent_lower_bound"] = True
    if provider == "claude" and model["reading"] == "dispatch_token_estimate":
        row["spend_lower_bound"] = None if expired else pace.get("spend_lower_bound")
        row["pace_reason"] = "unmeasured" if expired else pace.get("pace_reason", "unmeasured")
        row["pace_deficit_pct_per_hour"] = None if expired else panel_values.number(pace.get("pace_deficit_pct_per_hour"))
    return row


def _pool_routing(pool_state: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(pool_state, Mapping) or not pool_state:
        return {"state": "unknown", "reason": "no_routing_reading", "source": "pool_status"}
    status, reason = pool_state.get("status"), pool_state.get("pace_reason")
    if status == "near_cap":
        return {"state": "held", "reason": str(reason) if isinstance(reason, str) else "near_cap", "source": "pool_status"}
    if status == "cool":
        plan_note = ((pool_state.get("plan_problem") or pool_state.get("target_reason"))
                     if pool_state.get("spend_allowed") is not True else None)
        return {"state": "admitting", "reason": str(plan_note) if isinstance(plan_note, str) else None, "source": "pool_status"}
    return {"state": "unknown", "reason": str(reason) if isinstance(reason, str) else "no_routing_reading", "source": "pool_status"}


def _credit_routing(
    model: Mapping[str, Any] | None, balance: float | None, fresh: bool, pool_states: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    if model is not None and model.get("use") == "api_batch":
        return {"state": "not_routed", "reason": "api_batch_only", "source": "credit_pool"}
    if fresh and balance == 0:
        return {"state": "held", "reason": "credit_used_up", "source": "credit_pool"}
    if model is not None and model.get("reading") == "plan_credits":
        if not fresh or balance is None:
            return {"state": "unknown", "reason": "balance_unmeasured", "source": "credit_pool"}
        parent = _pool_routing(pool_states.get(subscriptions.POOL_IDS.get(str(model.get("account") or ""), "")))
        if parent["state"] == "held" and parent["reason"] in {"conserve", "cto_reserve"}:
            return parent
        return {"state": "admitting", "reason": None, "source": "credit_pool"}
    return {"state": "pinned_only" if fresh else "unknown",
            "reason": "api_key_route" if fresh else "stale_reading", "source": "credit_pool"}


def _limit_base(
    item_id: str, pool: str, account: str, window: str, kind_label: str, *,
    unit: str | None, comes_back_kind: str | None, reading_at: datetime | None,
    age_s: float | None, source: str, routing: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": item_id, "pool_id": pool, "account": account, "window": window, "kind_label": kind_label,
        "category": "unknown", "reason": None, "exhausted": False,
        "runs_out_at": None, "runs_out_in_s": None, "shortfall_s": None,
        "comes_back_at": None, "comes_back_kind": comes_back_kind, "resets_in_s": None,
        "forecast": None, "left_pct": None, "projected_left_pct": None, "projected_left": None, "balance": None,
        "unit": unit, "severity": None,
        "reading_at": panel_values.isoformat_z(reading_at) if reading_at is not None else None,
        "reading_age_s": round(age_s, 1) if age_s is not None else None,
        "reading_source": source, "routing": routing,
    }


def _set_runs_out(item: dict[str, Any], dt: datetime, resets_at: datetime | None, now: datetime, *, exhausted: bool = False) -> dict[str, Any]:
    item.update(
        category="runs_out", exhausted=exhausted, runs_out_at=panel_values.isoformat_z(dt),
        runs_out_in_s=0 if exhausted else round((dt - now).total_seconds()),
        shortfall_s=max(0, round((resets_at - (now if exhausted else dt)).total_seconds())) if resets_at else None,
        projected_left=0.0 if item["window"] == "credit" else None, projected_left_pct=0,
    )
    return item


def _weekly_limit(
    name: str, pool: str, row: Mapping[str, Any], pool_state: Mapping[str, Any] | None,
    now: datetime,
) -> dict[str, Any]:
    reading, weekly = panel_values.mapping(row.get("reading")), panel_values.mapping(row.get("weekly"))
    read_dt = subscriptions._moment(reading.get("read_at"))
    age_s = max(0.0, (now - read_dt).total_seconds()) if read_dt is not None else None
    item = _limit_base(f"{pool}:weekly", pool, subscriptions.account_display_name(name), "weekly", "Weekly", unit="pct", comes_back_kind="reset",
                       reading_at=read_dt, age_s=age_s, source="provider" if read_dt else "unknown",
                       routing=_pool_routing(pool_state))
    uh = _pool_forecast(pool_state)
    pstate = panel_values.mapping(pool_state)
    item["forecast"] = uh["text"]
    if isinstance(pstate.get("verdict"), str):
        item["verdict"] = pstate["verdict"]
        item["verdict_label"] = pstate.get("verdict_label")
        item["projected_expire_pct"] = pstate.get("projected_expire_pct")
        item["required_burn_pct_per_hour"] = pstate.get("required_burn_weekly_pct_per_hour")
        item["held_by_line"] = pstate.get("held_by_line")
        item["full_speed"] = pstate.get("full_speed")
    resets_at = subscriptions._moment(pstate.get("announced_reset_at") or weekly.get("resets_at"))
    fresh_ok = reading.get("status") == "fresh" and weekly.get("status") == "ok"
    used = subscriptions._window_used_pct(weekly) if fresh_ok else None
    if used is not None:
        item["left_pct"] = round(max(0.0, 100.0 - used), 1)
    if fresh_ok and resets_at is not None:
        item["comes_back_at"], item["resets_in_s"] = panel_values.isoformat_z(resets_at), round((resets_at - now).total_seconds())
    if uh["reason"] == "weekly_used_up" and read_dt is not None:
        return _set_runs_out(item, read_dt, resets_at, now, exhausted=True)
    if uh["status"] == "runs_out":
        runs_out_dt = subscriptions._moment(uh["runs_out_at"])
        if runs_out_dt is not None and resets_at is not None and runs_out_dt < resets_at:
            return _set_runs_out(item, runs_out_dt, resets_at, now)
        item["reason"] = "runout_time_unknown"
        return item
    if uh["status"] in {"red", "amber"}:
        item.update(category="unspent", severity=uh["status"], projected_left_pct=uh["projected_left_pct"])
    elif uh["status"] == "green":
        item.update(category="fine", projected_left_pct=uh["projected_left_pct"])
    else:
        item["reason"] = str(uh.get("reason") or reading.get("status") or "unknown")
    return item


def _session_limit(
    name: str, pool: str, row: Mapping[str, Any], pool_state: Mapping[str, Any] | None, now: datetime,
) -> dict[str, Any] | None:
    session, reading = panel_values.mapping(row.get("session")), panel_values.mapping(row.get("reading"))
    if not session or session.get("status") == "none":
        return None
    if session.get("status") == "unknown" and (session.get("reason") or session.get("reason_code")) == "not_reported":
        return None
    read_dt = subscriptions._moment(reading.get("read_at"))
    age_s = max(0.0, (now - read_dt).total_seconds()) if read_dt is not None else None
    item = _limit_base(f"{pool}:session", pool, subscriptions.account_display_name(name), "session", "5-hour", unit="pct", comes_back_kind="reset",
                       reading_at=read_dt, age_s=age_s, source="provider" if read_dt else "unknown",
                       routing=_pool_routing(pool_state))
    if reading.get("status") != "fresh":
        if reading.get("status") == "stale" and session.get("status") == "ok":
            item["reason"] = "stale_reading"
            return item
        return None
    used = subscriptions._window_used_pct(session) if session.get("status") == "ok" else None
    resets_at = subscriptions._moment(session.get("resets_at"))
    if used is None:
        item["reason"] = str(session.get("reason") or session.get("reason_code") or "no_session_window")
        return item
    item["left_pct"] = round(max(0.0, 100.0 - used), 1)
    if resets_at is not None:
        item["comes_back_at"], item["resets_in_s"] = panel_values.isoformat_z(resets_at), round((resets_at - now).total_seconds())
    if session.get("reset_passed") is True or (resets_at is not None and resets_at <= now):
        item["reason"] = "reset_passed"
        return item
    if used >= subscriptions._EXHAUSTED_USED_PCT and read_dt is not None:
        return _set_runs_out(item, read_dt, resets_at, now, exhausted=True)
    if resets_at is None or read_dt is None:
        item["reason"] = "reset_unknown"
        return item
    win_mins = panel_values.number(session.get("window_minutes"))
    pace = compute_usage_pace(used, resets_at.isoformat(), window_minutes=int(win_mins) if win_mins else 300, now=read_dt)
    if pace is None or not pace_is_visible(pace, kind="session"):
        item["reason"] = "no_pace" if pace is None else "too_early_in_window"
        return item
    if pace.get("will_last_to_reset") is False:
        runs_out_dt = subscriptions._after(read_dt, panel_values.number(pace.get("eta_seconds")))
        if runs_out_dt is not None and runs_out_dt < resets_at:
            item["forecast"] = subscriptions.speed_text(runs_out_dt, (resets_at - runs_out_dt).total_seconds(), "")
            return _set_runs_out(item, runs_out_dt, resets_at, now)
        item["reason"] = "runout_time_unknown"
        return item
    item["category"] = "fine"
    return item


def _credit_limit(
    credit_row: Mapping[str, Any], credit_status: Mapping[str, Any] | None, model: Mapping[str, Any] | None,
    account_row: Mapping[str, Any] | None, pool_states: Mapping[str, Mapping[str, Any]],
    thresholds: Mapping[str, float] | None, now: datetime,
) -> dict[str, Any] | None:
    if account_row and panel_values.mapping(account_row.get("plan")).get("ended") is True:
        return None
    pool_id = str(credit_row.get("id") or "")
    left_fig, spent_fig, exp_fig = (panel_values.mapping(credit_row.get(k)) for k in ("left", "spent", "expires_at"))
    balance, unit = _nonnegative(left_fig.get("value")), panel_values.choice(credit_row.get("unit"), {"USD", "credits", "CNY"})
    exp_str = panel_values.timestamp(exp_fig.get("value"))
    expiry_at = panel_values.parse_iso_datetime(exp_str) if exp_str and "T" in exp_str else None
    lower_bound = (
        credit_row.get("spent_lower_bound") is True or credit_row.get("spend_lower_bound") is True
        or (spent_fig.get("source") != "provider" and isinstance(credit_status, Mapping) and credit_status.get("spend_lower_bound") is True)
    )
    age_fig = next((f for f in (left_fig, spent_fig, exp_fig) if panel_values.number(f.get("age_s")) is not None), {})
    age_s = panel_values.number(age_fig.get("age_s"))
    observed_at = now - timedelta(seconds=age_s) if age_s is not None and age_s >= 0 else None
    fresh = observed_at is not None and age_s is not None and age_s <= subscriptions.STALE_AFTER_S
    raw_source = age_fig.get("source")
    source = raw_source if isinstance(raw_source, str) and raw_source in {"provider", "estimate"} else "unknown"
    item = _limit_base(pool_id, pool_id, str(credit_row.get("account") or pool_id), "credit",
                       "Plan credits" if credit_row.get("kind") == "plan_credits" else "Prepaid credit",
                       unit=unit, comes_back_kind="renewal" if model else ("expiry" if expiry_at else None),
                       reading_at=observed_at, age_s=age_s, source=source,
                       routing=_credit_routing(model, balance, fresh, pool_states))
    item["balance"] = balance
    if expiry_at is not None:
        item["comes_back_at"], item["resets_in_s"] = panel_values.isoformat_z(expiry_at), round((expiry_at - now).total_seconds())
    refusal = (
        ("no_reading" if observed_at is None else "stale_reading") if not fresh
        else "lower_bound_spend" if lower_bound
        else "expired" if expiry_at is not None and expiry_at <= now
        else "balance_unmeasured" if balance is None or unit is None
        else None
    )
    if refusal is not None:
        item["reason"] = refusal
        return item
    assert balance is not None and observed_at is not None
    if balance == 0.0:
        return _set_runs_out(item, observed_at, expiry_at, now, exhausted=True)
    if expiry_at is None:
        item["reason"] = "no_expiry"
        return item
    hours_rem = (expiry_at - observed_at).total_seconds() / 3600.0
    burn_pct: float | None = None
    if spent_fig.get("source") == "provider":
        deficit = panel_values.number(credit_row.get("pace_deficit_pct_per_hour"))
        if deficit is not None and hours_rem > 0:
            burn_pct = max(0.0, 100.0 / hours_rem - deficit)
    elif isinstance(credit_status, Mapping) and "burn" not in (credit_status.get("unmeasured") or ()):
        burn_pct = panel_values.number(credit_status.get("burn_pct_per_hour"))
    if burn_pct is None or burn_pct < 0 or hours_rem <= 0:
        item["reason"] = "burn_rate_not_measured"
        return item
    burn_amt = burn_pct * balance / 100.0
    delta = balance - burn_amt * hours_rem
    if delta < -1e-9 and burn_amt > 0:
        runs_out_at = observed_at + timedelta(hours=balance / burn_amt)
        item["forecast"] = subscriptions.speed_text(runs_out_at, (expiry_at - runs_out_at).total_seconds(), "")
        return _set_runs_out(item, runs_out_at, expiry_at, now)
    left = round(max(0.0, delta), 2)
    left_pct = math.floor(max(0.0, min(100.0, left * 100.0 / balance)) + 0.5)
    item["forecast"] = subscriptions.speed_text(None, None, f"{left:,.0f} {unit}", "at the renewal" if model else "at the expiry")
    if left == 0.0 or (thresholds is not None and left_pct < thresholds["material_leftover_pct"]):
        item.update(category="fine", projected_left=left, projected_left_pct=left_pct)
        return item
    urgent = thresholds is not None and (item["resets_in_s"] or 0) <= thresholds["urgent_reset_hours"] * 3600
    item.update(category="unspent", severity="red" if urgent else "amber", projected_left=left, projected_left_pct=left_pct)
    return item


def build_limits(
    *, account_rows: Mapping[str, Mapping[str, Any]], active_pools: Mapping[str, str],
    pool_states: Mapping[str, Mapping[str, Any]], credit_rows: list[dict[str, Any]],
    credit_statuses: Mapping[str, Mapping[str, Any]], credit_models: Mapping[str, Mapping[str, Any]],
    thresholds: Mapping[str, float] | None, now: datetime,
) -> dict[str, Any]:
    """Single server-side ranking of weekly, 5-hour and prepaid credit limits from existing readings."""
    buckets: dict[str, list[dict[str, Any]]] = {"runs_out": [], "unspent": [], "fine": [], "unknown": []}
    for name, pool in active_pools.items():
        row = account_rows.get(name, {})
        if panel_values.mapping(row.get("plan")).get("ended") is True:
            continue
        pstate = pool_states.get(pool)
        weekly = _weekly_limit(name, pool, row, pstate, now)
        buckets[weekly["category"]].append(weekly)
        session = _session_limit(name, pool, row, pstate, now)
        if session is not None:
            buckets[session["category"]].append(session)
    for credit_row in credit_rows:
        pid = str(credit_row.get("id") or "")
        model = credit_models.get(pid)
        acct = account_rows.get(str(model["account"])) if model and "account" in model else None
        credit = _credit_limit(credit_row, credit_statuses.get(pid), model, acct, pool_states, thresholds, now)
        if credit is not None:
            buckets[credit["category"]].append(credit)
    buckets["runs_out"].sort(key=lambda i: (0 if i["exhausted"] else 1, i["runs_out_in_s"] if i["runs_out_in_s"] is not None else math.inf, -(i["shortfall_s"] or 0), i["id"]))
    buckets["unspent"].sort(key=lambda i: (i["resets_in_s"] if i["resets_in_s"] is not None else math.inf, 0 if i["severity"] == "red" else 1, i["id"]))
    buckets["fine"].sort(key=lambda i: (i["resets_in_s"] if i["resets_in_s"] is not None else math.inf, i["id"]))
    order = {"weekly": 0, "session": 1, "credit": 2}
    buckets["unknown"].sort(key=lambda i: (order.get(i["window"], 3), i["id"]))
    lead = next((buckets[k][0] for k in ("runs_out", "unspent", "unknown") if buckets[k]), None)
    return {"generated_at": panel_values.isoformat_z(now), "lead": lead, **buckets}


async def _gemini_credit(
    ctx: MonitorContext, account: str, data: dict[str, Any], access: dict[str, Any], revision: str, now: datetime,
) -> dict[str, Any]:
    valid_through = subscriptions._plan_day(data.get("valid_until"))
    observed_at = data.get("fetched_at")
    valid = valid_through is not None and valid_through.date() >= now.date()
    expires_at = None
    if valid_through is not None and valid_through.date() < date.max:
        expires_at = panel_values.isoformat_z(valid_through + timedelta(days=1))
    spent = _nonnegative(data.get("usage_usd")) if valid else None
    left = _nonnegative(data.get("estimated_remaining_usd")) if valid else None
    pool = f"gemini:{account}:api_credit"
    row = _credit(pool, f"Google AI plan {account}", "USD",
                  spent=_figure(spent, "estimate", observed_at), left=_figure(left, "estimate", observed_at),
                  expiry=_figure(expires_at, "estimate", observed_at))
    if row["spent"]["value"] is not None:
        row["spend_since"] = panel_values.timestamp(data.get("starts_on"))
    if access:
        requests, tokens = await asyncio.gather(
            _read_report(ctx, revision, f"{pool}:requests",
                         lambda: _google_usage(access, datetime.now(UTC), tokens=False)),
            _read_report(ctx, revision, f"{pool}:tokens",
                         lambda: _google_usage(access, datetime.now(UTC), tokens=True)),
        )
        row["project_usage_24h"] = {"requests": requests, "input_tokens": tokens}
    return row


def _read_local(ctx: MonitorContext) -> dict[str, Any]:
    now = datetime.now(UTC)
    tasks = ctx.roots.batch_state_dir / "tasks"
    snapshot = subscriptions.subscriptions_snapshot(now=now)
    config = subscriptions.pace_config_or_none()
    return {
        "observed_at": panel_values.isoformat_z(now),
        "accounts": {row["account"]: row for provider in snapshot["providers"] for row in provider["accounts"]},
        "active_pools": subscriptions.shown_pool_ids(),
        "credit_models": config["credit_pools"] if config is not None else {},
        "credits": subscriptions.credit_pool_statuses(
            snapshot, config, now=now, readings=subscriptions.READINGS, tasks=tasks,
        ),
        "gemini": (
            state_router._cached_credit_estimate(
                "gemini", tasks, now, gemini_api_credit_estimates, _ORIG_GEMINI_API_CREDIT_ESTIMATES,
            )
            if prepaid_status.iter_task_record_stats is _ORIG_ITER_TASK_RECORD_STATS
            else gemini_api_credit_estimates(tasks, now=now)
        ),
        "api": get_api_accounts_snapshot(),
        "pool_configuration_readable": config is not None,
    }


def warm_ai_accounts(ctx: MonitorContext) -> None:
    """Start the first local collection before requests arrive."""
    schedule_cache_refresh(ctx_scoped_ttl_key(ctx, _SCHEMA), _LOCAL_TTL_S, partial(_read_local, ctx))


def _other_credits(api_accounts: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for agent, name in (("openrouter", "OpenRouter"), ("deepseek", "DeepSeek")):
        row = api_accounts.get(agent, {})
        at = row.get("fetched_at") if row.get("freshness") in {"fresh", "stale_last_good"} else None
        if agent == "openrouter":
            credit = _credit("openrouter:api_credit", name, "USD",
                             spent=_figure(_nonnegative(row.get("usage_usd")), "provider", at),
                             left=_figure(_nonnegative(row.get("account_remaining_usd")), "provider", at))
            credit["spend_scope"] = "Key lifetime"
            result.append(credit)
        else:
            unit = panel_values.choice(row.get("currency"), {"USD", "CNY"})
            result.append(_credit("deepseek:api_credit", name, unit,
                                  left=_figure(_nonnegative(row.get("total_balance")) if unit else None,
                                               "provider", at)))
    return result


@router.get("/api/ai-accounts/v1")
async def ai_accounts(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """List subscription windows, prepaid credit figures and server-ranked limits with provenance and age."""
    cached = await asyncio.to_thread(
        cache_get_or_refresh, ctx_scoped_ttl_key(ctx, _SCHEMA), _LOCAL_TTL_S, partial(_read_local, ctx),
        wait_s=SWR_DORMANT_READ_WAIT_S,
    )
    if cached is None:
        return JSONResponse({"detail": "AI account figures warming"}, status_code=503,
                            headers={"Retry-After": "2", "Cache-Control": "no-store"})
    local = cast("dict[str, Any]", cached[0])
    reporting, revision = _read_reporting(ctx)
    now = datetime.now(UTC)
    # Read fast local subscription, pace and in-memory API readings fresh on every request
    # so AI Accounts never serves a dormant-cache subscription snapshot that disagrees with Subscriptions.
    fresh_snapshot = subscriptions.subscriptions_snapshot(now=now)
    fresh_config = subscriptions.pace_config_or_none()
    fresh_active_pools = subscriptions.shown_pool_ids()
    fresh_api = get_api_accounts_snapshot()
    rows = {
        row["account"]: row
        for provider in fresh_snapshot.get("providers") or []
        for row in provider.get("accounts") or []
        if isinstance(row, dict) and isinstance(row.get("account"), str)
    }
    thresholds = (fresh_config or {}).get("unspent_headroom")
    credit_models = fresh_config["credit_pools"] if fresh_config is not None else local["credit_models"]
    pool_states = subscriptions.pool_statuses(
        fresh_snapshot, config=fresh_config, now=now, readings=subscriptions.READINGS,
    )
    pool_states = subscriptions.with_announced_reset(
        pool_states, fresh_snapshot, subscriptions.announced_codex_reset(ctx.roots.batch_state_dir, now),
        config=fresh_config, now=now,
    )
    credit_statuses = dict(local["credits"])
    for pool, model in credit_models.items():
        if model.get("enabled") and model.get("reading") == "plan_credits":
            credit_statuses[pool] = subscriptions.credit_pool_status(
                pool, model, rows.get(model["account"], {}), now=now, readings=subscriptions.READINGS,
            )
    monthly = (
        _monthly_credit(ctx, pool, data, credit_models[pool], rows.get(data["account"], {}),
                        reporting, revision, local["observed_at"], now)
        for pool, data in credit_statuses.items()
        if pool in credit_models
    )
    gemini = (
        _gemini_credit(ctx, account, data, panel_values.mapping((reporting or {}).get(f"gemini:{account}:api_credit")),
                       revision, now)
        for account, data in local["gemini"].items()
    )
    credits = await asyncio.gather(*monthly, *gemini)
    credit_rows = [*credits, *_other_credits(fresh_api)]
    limits = build_limits(
        account_rows=rows,
        active_pools=fresh_active_pools,
        pool_states=pool_states,
        credit_rows=credit_rows,
        credit_statuses=credit_statuses,
        credit_models=credit_models,
        thresholds=thresholds,
        now=now,
    )
    headers = {
        **panel_values.snapshot_headers(cached[1], subscriptions.STALE_AFTER_S),
        "Cache-Control": "no-store",
    }
    return JSONResponse({
        "schema_version": _SCHEMA,
        "generated_at": panel_values.isoformat_z(now),
        "pool_configuration_readable": fresh_config is not None,
        "subscriptions": _subscription_rows(
            rows, fresh_active_pools, now, pool_states,
        ),
        "credit_pools": credit_rows,
        "limits": limits,
    }, headers=headers)
