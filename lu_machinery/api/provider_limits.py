"""Today's use of the provider models that have a daily request limit (#3948).

The snapshot collector reads the provider's meter; a page request never does. The limits, the watched
models and the schedule are in ``provider_limits.yaml``. A reading that cannot be proven is "unknown", never
zero. Project names, keys and provider errors never leave this module, not even in a log line.
"""

from __future__ import annotations

import http.client
import logging
import os
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import jwt
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.config_layer import load_config_data
from lu_machinery.fleet import account_watch

from . import ai_accounts
from .monitor_context import MonitorContext, get_ctx
from .panel_values import isoformat_z, mapping, parse_iso_datetime, rows
from .state_helpers import cache_get_stored, cache_set, ctx_scoped_ttl_key

logger = logging.getLogger(__name__)
router = APIRouter()

KEY_FILE_ENV = "LU_PROVIDER_LIMITS_KEY_FILE"
PROJECTS_FILE_ENV = "LU_PROVIDER_LIMITS_PROJECTS_FILE"
_SCHEMA = "provider-limits.v1"
_FILE_LIMIT = 32_768  # not-a-parameter: a key file is about 2 kB
_HOST = "monitoring.googleapis.com"
_METERS = "generativelanguage.googleapis.com/quota/"
_DAY_ZONE = "America/Los_Angeles"  # not-a-parameter: the provider's day


class AccessUnreadable(ValueError):
    """The private files are configured, but do not hold what is needed. Never says what they hold."""


def settings() -> dict[str, Any]:
    return mapping(load_config_data("provider_limits.yaml"))


def provider_day(now: datetime) -> tuple[datetime, datetime]:
    """Start and end of the provider's day that holds ``now``, in UTC. A day has 23 to 25 hours."""
    zone = ZoneInfo(_DAY_ZONE)
    today = now.astimezone(zone).date()
    start, end = (datetime.combine(day, time(), zone).astimezone(UTC) for day in (today, today + timedelta(days=1)))  # not-a-parameter: the next calendar day
    return start, end


def _private_json(ctx: MonitorContext, name: str) -> dict[str, Any] | None:
    """The private file that the environment names, or None when it names none."""
    configured = os.environ.get(name)
    if not configured:
        return None
    path = Path(configured)
    try:
        # A Monitor on fixture roots never reads a file of the host.
        if ctx.root is not None and not path.resolve().is_relative_to(ctx.root):
            return None
        if not path.is_absolute():
            raise AccessUnreadable
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fd = safe_open_below(dir_fd, path.name, os.O_RDONLY)
        finally:
            os.close(dir_fd)
        with os.fdopen(fd, "rb") as stream:
            loose = os.fstat(stream.fileno()).st_mode & 0o077
            raw = stream.read(_FILE_LIMIT + 1)
        if loose or len(raw) > _FILE_LIMIT:
            raise AccessUnreadable
        value = json_depth.loads(raw, max_depth=4)  # not-a-parameter: both files are flat
    except (OSError, RuntimeError, ValueError):
        raise AccessUnreadable from None
    if not isinstance(value, dict):
        raise AccessUnreadable
    return value


def _bearer(key: Mapping[str, Any], now: datetime) -> dict[str, str]:
    """Google takes a JWT that the service account signed itself, so there is no token to fetch or keep."""
    email, issued = key.get("client_email"), int(now.timestamp())
    if key.get("type") != "service_account" or not isinstance(email, str):
        raise AccessUnreadable
    claims = {"iss": email, "sub": email, "aud": f"https://{_HOST}/", "iat": issued, "exp": issued + 3600}
    try:
        token = jwt.encode(claims, key["private_key"], algorithm="RS256", headers={"kid": key["private_key_id"]})
    except (KeyError, TypeError, ValueError, jwt.PyJWTError):
        raise AccessUnreadable from None
    return {"Authorization": f"Bearer {token}"}


def _pages(project: str, kind: str, params: dict[str, str], headers: dict[str, str]) -> Iterator[dict[str, Any]]:
    for page in ai_accounts._pages(_HOST, f"/v3/projects/{project}/{kind}", {**params, "prettyPrint": "false"},
                                   headers, google=True):
        if page.get("unreachable"):  # a region did not answer, so the sum would be too low
            raise ai_accounts.UnreadableReport
        yield page


def _request_meters(project: str, own: str, headers: dict[str, str]) -> list[str]:
    """The meters that count requests per model. The provider answers a question about one meter at a time."""
    meters = [
        row["type"]
        for page in _pages(project, "metricDescriptors",
                           {"filter": f'{own} AND metric.type = starts_with("{_METERS}")'}, headers)
        for row in page.get("metricDescriptors", [])
        if row["type"].startswith(_METERS) and row["type"].endswith("/usage") and "request" in row["type"]
        and any(label["key"] == "model" for label in row.get("labels", []))
    ]
    if not meters:  # without a meter, silence proves nothing
        raise ai_accounts.UnreadableReport
    return meters


def _read_project(
    project: object, headers: dict[str, str], models: list[dict[str, Any]], start: datetime, now: datetime,
    deadline: float,
) -> dict[tuple[str, str], int]:
    """Requests since ``start`` per watched model and meter name. A model without a series was not used."""
    if not isinstance(project, str) or re.fullmatch(r"[a-z0-9-]{1,63}", project) is None:
        raise AccessUnreadable
    # The project in the address may show the figures of others as well, so the filter names the project again.
    own = f"project = {project}" if project.isdigit() else f'project = "{project}"'
    model_of = {name: _watched(row) for row in models for name in _watched(row)}
    names = ", ".join(f'"{name}"' for name in model_of)
    counts: dict[tuple[tuple[str, str], str, object], int] = defaultdict(int)
    for meter in _request_meters(project, own, headers):
        if monotonic() > deadline:
            raise TimeoutError
        for page in _pages(project, "timeSeries", {
            "filter": f'{own} AND metric.type = "{meter}" AND metric.labels.model = one_of({names})',
            "interval.startTime": isoformat_z(start), "interval.endTime": isoformat_z(now),
            "view": "FULL", "pageSize": "2000",  # not-a-parameter: keeps a page below the reader's size bound
        }, headers):
            for series in page.get("timeSeries", []):
                labels = series["metric"]["labels"]
                for point in series["points"]:
                    at, count = parse_iso_datetime(point["interval"]["endTime"]), int(point["value"]["int64Value"])
                    if at is None or count < 0:
                        raise ai_accounts.UnreadableReport
                    if start < at <= now:
                        counts[model_of[labels["model"]], meter, labels.get("limit_name")] += count
    # One request counts against several limits (a minute, a day, a tier), each with its own series. Adding those
    # up would count it twice, so the fullest limit gives the number.
    used = {_watched(row): 0 for row in models}
    for (model, _meter, _limit), count in counts.items():
        used[model] = max(used[model], count)
    return used


def _watched(model: Mapping[str, Any]) -> tuple[str, str]:
    """What a count belongs to. After a change of the meter name the old count says nothing about the model."""
    return model["model"], model["meter_name"]


def _asked(config: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(config["accounts"]), tuple(_watched(row) for row in config["models"])


def _key(ctx: MonitorContext, part: str) -> str:
    return ctx_scoped_ttl_key(ctx, _SCHEMA, part)


def _stored(ctx: MonitorContext) -> dict[str, Any]:
    entry = cache_get_stored(_key(ctx, "reading"))
    return mapping(entry[0]) if entry is not None else {}


def refresh(ctx: MonitorContext, now: datetime) -> None:
    """Read the meter of every account once. After a failure the last good reading stays until it is stale."""
    config, before = settings(), mapping(_stored(ctx).get("accounts"))
    start, _end = provider_day(now)
    deadline = monotonic() + config["read_timeout_s"]
    accounts: dict[str, Any] = {}
    projects: dict[str, Any] = {}
    headers: dict[str, str] = {}
    failure = None
    try:
        key, named = _private_json(ctx, KEY_FILE_ENV), _private_json(ctx, PROJECTS_FILE_ENV)
        if key is None or named is None:
            failure = "not_configured"
        else:
            projects, headers = named, _bearer(key, now)
    except AccessUnreadable:
        failure = "access_unreadable"
    for account in config["accounts"]:
        kept = mapping(before.get(account))
        if account in projects and kept.get("project") != projects[account]:
            kept = {}  # another project's count
        reason = failure or ("not_configured" if account not in projects else None)
        if reason is None:
            try:
                used = _read_project(projects[account], headers, config["models"], start, now, deadline)
                accounts[account] = {"read_at": now, "used": used, "project": projects[account]}
                continue
            except AccessUnreadable:
                reason = "access_unreadable"
            except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                reason = "provider_error"
        if reason != "not_configured":
            logger.warning("provider limits: account %s not read: %s", account, reason)
        accounts[account] = {**kept, "reason": reason}
    cache_set(_key(ctx, "reading"), {"attempted_at": now, "asked": _asked(config), "accounts": accounts})


def refresh_if_due(ctx: MonitorContext, now: datetime | None = None) -> None:
    """The collector's job: read when it is time, then send the notice if it is time for that.

    A reading is also due when a new day began, when the clock was set back and when other models are watched.
    """
    now, config = now or datetime.now(UTC), settings()
    stored = _stored(ctx)
    attempted = stored.get("attempted_at")
    if (attempted is None or not timedelta(0) <= now - attempted < timedelta(seconds=config["refresh_s"])
            or attempted < provider_day(now)[0] or stored["asked"] != _asked(config)):
        refresh(ctx, now)
        _notify_if_due(ctx, now)


def _proves_nothing(read_at: datetime | None, now: datetime, stale_after_s: float) -> str | None:
    """Why a reading of ``read_at`` says nothing about the provider's day at ``now``, or None."""
    if read_at is None:
        return "not_read_yet"
    if read_at > now:
        return "clock_changed"
    if read_at < provider_day(now)[0]:
        return "new_day"
    return "stale_reading" if (now - read_at).total_seconds() > stale_after_s else None


def expire(answer: dict[str, Any], now: datetime) -> bool:
    """Judge a stored answer of the route again when it is served; whether a number had to be withdrawn."""
    end, withdrawn = isoformat_z(provider_day(now)[1]), False
    answer["next_day_at"] = end
    for row in rows(answer.get("limits"), 1000):  # not-a-parameter: the schema allows fewer models
        read_at = parse_iso_datetime(row["read_at"])
        row.update(next_day_at=end, age_s=round((now - read_at).total_seconds(), 1) if read_at else None)
        reason = _proves_nothing(read_at, now, answer["stale_after_s"])
        if reason and row["state"] != "unknown":
            row.update(used_today=None, left=None, state="unknown", reason=reason)
            withdrawn = True
    return withdrawn


def payload(ctx: MonitorContext, now: datetime) -> dict[str, Any]:
    """One row for every watched model of every account, from the stored reading alone."""
    config, readings = settings(), mapping(_stored(ctx).get("accounts"))
    _start, end = provider_day(now)
    notice = config["notice"]
    last_hours = end - now <= timedelta(hours=notice["hours_before_end"])
    limits = []
    for account, label in config["accounts"].items():
        reading = mapping(readings.get(account))
        read_at = reading.get("read_at")
        age_s = (now - read_at).total_seconds() if read_at else None
        reason = _proves_nothing(read_at, now, config["stale_after_s"])
        if reason:
            reason = reading.get("reason", reason)
        for model in config["models"]:
            limit = model["requests_per_day"]
            used = None if reason else reading["used"].get(_watched(model))
            left = None if used is None else max(0, limit - used)
            if left is None:
                state = "unknown"
            elif left == 0:
                state = "used_up"
            else:
                state = "left_over" if last_hours and left * 100 > limit * notice["left_over_pct"] else "ok"
            limits.append({
                "account": account, "account_label": label, "model": model["model"],
                "used_today": used, "limit": limit, "left": left, "state": state,
                "reason": (reason or "not_read_yet") if used is None else None,
                "read_at": isoformat_z(read_at) if read_at else None,
                "age_s": round(age_s, 1) if age_s is not None else None,
                "next_day_at": isoformat_z(end), "limit_read_on": model["limit_read_on"],
            })
    return {"schema_version": _SCHEMA, "generated_at": isoformat_z(now), "next_day_at": isoformat_z(end),
            "stale_after_s": config["stale_after_s"], "limits": limits}


def _notify_if_due(ctx: MonitorContext, now: datetime) -> None:
    """At most one notice a day. The day in its key makes Fleet Comms refuse a second one after a restart."""
    notice = settings()["notice"]
    if not notice["enabled"]:
        return
    limits, (start, end) = payload(ctx, now)["limits"], provider_day(now)
    waiting = [row for row in limits if row["state"] == "left_over"]
    sent = cache_get_stored(_key(ctx, "notice"))
    if not waiting or (sent is not None and sent[0] == start):
        return
    unread = sorted({row["account_label"] for row in limits if row["state"] == "unknown"})
    lines = [f"Daily voice limits: this room is lost when the provider's day ends at {end:%H:%M} UTC."]
    lines += [f"- {row['account_label']}, {row['model']}: {row['left']} of {row['limit']} left" for row in waiting]
    if unread:
        lines.append(f"Not known: {', '.join(unread)}.")
    lines.append("The Monitor cannot see whether recordings wait. If none do, nothing is needed.")
    if account_watch._default_notify(notice["recipient"], "\n".join(lines), f"provider-limits-{start:%Y-%m-%d}"):
        cache_set(_key(ctx, "notice"), start)
    else:
        logger.warning("provider limits: the notice was not accepted")


@router.get("/api/provider-limits/v1")
def provider_limits(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """List today's use, limit and room of every watched provider model per account, from the stored reading."""
    return JSONResponse(payload(ctx, datetime.now(UTC)), headers={"Cache-Control": "no-store"})
