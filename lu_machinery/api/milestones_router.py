"""Cached GitHub milestone summaries, open issue progress, and bounded 14-day history for the fleet."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from lu_machinery.api.config import monitor_projects
from lu_machinery.github_rest_cache import GitHubRestError, GitHubRestRateLimited, GitHubRestTimeout, shared_cache
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    FleetRepoError,
    load_fleet_repos,
    resolve_active_fleet_repo,
)

from .git_hygiene_router import confirmed_public_by_key
from .monitor_context import MonitorContext, get_ctx
from .opsec_sanitize import sanitize_text
from .panel_values import isoformat_z, snapshot_headers, timestamp
from .project_status import project_status
from .snapshot_store import MILESTONES_STALE_AFTER_S
from .state_helpers import cache_get_stored, ctx_scoped_ttl_key, schedule_cache_refresh

router = APIRouter()
REFRESH_SECONDS = 300.0
REPOSITORY_TIMEOUT_SECONDS = 20.0
MAX_PAGES = 20
FRESHNESS = "Refreshes every 5 minutes while this page is open; healthy data is at most 7 minutes old. Older data and failures are marked."
FRESHNESS_BOUND_SECONDS = MILESTONES_STALE_AFTER_S

HISTORY_DAYS = 14
HISTORY_REFRESH_SECONDS = 3600.0
HISTORY_FRESHNESS_BOUND_SECONDS = 5400.0
# Measured on agentic-machinery/machinery (2026-12-15): 12 pages / 1,130 closed items took 15.75 s
# uncontended (~1.3 s/page; >20 s under contention). Allow 30 pages (2.5x headroom) and 90 s per
# repository on the hourly background thread so busy repos finish without holding up current goals
# or other repositories.
HISTORY_REPOSITORY_TIMEOUT_SECONDS = 90.0
HISTORY_PAGE_TIMEOUT_SECONDS = 15.0
HISTORY_MAX_PAGES = 30
LANDED_RECENTLY_LIMIT = 3
LANDED_RECENTLY_MAX = 20
LANDED_24H_WINDOW = timedelta(hours=24)
HISTORY_FRESHNESS = (
    "Refreshes at most hourly or at the UTC day change; covers the last 14 completed UTC days. "
    "Reopened issues are not tracked."
)


class _StaleMilestonePages(GitHubRestError):
    """The adapter supplied cached pages without a fresh upstream reading."""


def _utc_now() -> datetime:
    """Module-level UTC clock seam for deterministic history-window and day-rollover tests."""
    return datetime.now(UTC)


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _text(value: Any) -> str:
    return sanitize_text(value) if isinstance(value, str) else ""


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


type Confirmed = frozenset[tuple[str, str]]


def _confirmed(ctx: MonitorContext | None) -> Confirmed:
    """The current public pairs from the one authority; no context confirms nothing."""
    return frozenset() if ctx is None else confirmed_public_by_key(ctx)


def _row_is_private(row: dict[str, Any], confirmed: Confirmed) -> bool:
    """A collected row is served public only while its exact ``(key, repository)`` is still confirmed."""
    key, slug = row.get("key"), row.get("repository")
    return (row.get("private") is not False or not isinstance(key, str) or not isinstance(slug, str)
            or (key, slug.lower()) not in confirmed)


def _resolve(repo: FleetRepo, confirmed: Confirmed) -> tuple[str | None, bool]:
    """The active slug (None when it does not resolve) and whether it is private for this collection."""
    try:
        slug = resolve_active_fleet_repo(repo.key, repos={repo.key: repo}).active_github
    except FleetRepoError:
        return None, True
    return slug, (repo.key, slug.lower()) not in confirmed


def _milestone(raw: dict[str, Any], *, private: bool) -> dict[str, Any]:
    opened, closed = _count(raw.get("open_issues")), _count(raw.get("closed_issues"))
    if opened is None or closed is None or not _count(raw.get("number")):
        raise GitHubRestError("invalid milestone counts or number")
    total = opened + closed if opened is not None and closed is not None else None
    percent = round(100 * closed / total, 1) if total else (0.0 if total == 0 else None)
    # Private metadata never enters the response, including milestone titles,
    # descriptions, dates, numbers and links. The registry supplies the repo id.
    return {
        "number": None if private else _count(raw.get("number")),
        "title": None if private else _text(raw.get("title")),
        "description_first_line": None if private else _text((raw.get("description") or "").splitlines()[0]
            if isinstance(raw.get("description"), str) and raw["description"].splitlines() else ""),
        "due_on": None if private else timestamp(raw.get("due_on")),
        "open_issues": opened,
        "closed_issues": closed,
        "percent_complete": percent,
        "issues_status": "withheld" if private else "unknown",
        "issues": [],
    }


def _read_pages(
    path: str,
    *,
    deadline: float,
    stats: dict[str, int],
    max_pages: int = MAX_PAGES,
    timeout_seconds: float = REPOSITORY_TIMEOUT_SECONDS,
    page_timeout_seconds: float = 5.0,
) -> tuple[list[dict[str, Any]], bool]:
    """Walk conditional collection pages; hitting the ceiling is explicit partial data."""
    rows = []
    cache = shared_cache()
    for _ in range(max_pages):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitHubRestTimeout(timeout_seconds)
        stats["rest_reads"] += 1
        result = cache.get_json(path, timeout=min(page_timeout_seconds, remaining))
        if result.status == 404:
            raise GitHubRestError("milestone source not found", status=404)
        if result.stale:
            raise _StaleMilestonePages("milestone source is stale")
        if not isinstance(result.body, list) or any(not isinstance(row, dict) for row in result.body):
            raise ValueError("invalid milestone source")
        rows.extend(result.body)
        if not result.link_next:
            return rows, True
        path = result.link_next
    return rows, False


def _repository(repo: FleetRepo, *, confirmed: Confirmed = frozenset()) -> dict[str, Any]:
    observed_at = _utc_now().isoformat()
    # The slug is resolved first: public evidence is for that exact slug, never for the key alone.
    slug, private = _resolve(repo, confirmed)
    entry: dict[str, Any] = {
        "key": repo.key,
        "name": None if private else repo.local_name,
        "repository": None,
        "private": private,
        "status": "unknown",
        "reason": None,
        "observed_at": observed_at,
        "rest_reads": 0,
        "milestones": [],
    }
    deadline = time.monotonic() + REPOSITORY_TIMEOUT_SECONDS
    if slug is None:
        return {**entry, "reason": "repository_resolution_failed"}
    if not private:
        entry["repository"] = slug
    try:
        rows, complete = _read_pages(
            f"repos/{slug}/milestones?state=open&per_page=100", deadline=deadline, stats=entry,
        )
        entry["milestones"] = [_milestone(row, private=private) for row in rows if row.get("state") == "open"]
        entry["status"] = "ok" if complete else "partial"
        entry["reason"] = None if complete else "milestone_page_limit"
        if private or not entry["milestones"]:
            return entry
        # One repository-wide collection, never one call per milestone.
        issues, issues_complete = _read_pages(
            f"repos/{slug}/issues?milestone=*&state=open&per_page=100", deadline=deadline, stats=entry,
        )
        by_number = {item["number"]: item for item in entry["milestones"]}
        for issue in issues:
            milestone = issue.get("milestone")
            number = _count(issue.get("number"))
            if "pull_request" in issue or issue.get("state") != "open" or not isinstance(milestone, dict) or not number:
                continue
            target = by_number.get(milestone.get("number"))
            if target is None:
                continue
            target["issues"].append({
                "number": number, "title": _text(issue.get("title")),
                "url": f"https://github.com/{slug}/issues/{number}",
                "labels": [_text(label.get("name")) for label in (issue.get("labels") or []) if isinstance(label, dict)],
            })
        for milestone in entry["milestones"]:
            milestone["issues_status"] = "ok" if issues_complete else "partial"
        if not issues_complete:
            entry.update(status="partial", reason="issue_page_limit")
    except (GitHubRestError, GitHubRestTimeout, OSError, ValueError):
        # Raw exception text may contain a private endpoint or diagnostic.
        entry.update(status="unknown", reason="github_unavailable")
    return entry


def _has_uncollected_public_pairs(snapshot: object, confirmed: Confirmed) -> bool:
    """A pair confirmed now that the stored collection did not collect as public: a slug switch counts."""
    if not confirmed or not isinstance(snapshot, dict):
        return False
    collected = snapshot.get("_confirmed_public_pairs")
    return not isinstance(collected, frozenset) or bool(confirmed - collected)


def collect_milestones(*, confirmed: Confirmed = frozenset()) -> dict[str, Any]:
    """One collector for the live registry; failures never become zero milestones."""
    observed_at = _utc_now().isoformat()
    try:
        repos = list(load_fleet_repos().values())
    except FleetRepoError:
        return {
            "status": "unknown",
            "reason": "registry_unavailable",
            "observed_at": observed_at,
            "_confirmed_public_pairs": confirmed,
            "repositories": [],
        }
    if not repos:
        return {
            "status": "ok",
            "observed_at": observed_at,
            "_confirmed_public_pairs": confirmed,
            "repositories": [],
        }
    with ThreadPoolExecutor(max_workers=min(8, len(repos))) as pool:
        rows = list(pool.map(lambda repo: _repository(repo, confirmed=confirmed), repos))
    return {
        "status": "ok" if all(row["status"] == "ok" for row in rows) else "partial",
        "observed_at": observed_at,
        "_confirmed_public_pairs": confirmed,
        "repositories": rows,
    }


def _history_window(now: datetime) -> tuple[str, str, str, list[str], datetime]:
    today = now.astimezone(UTC).date()
    start_day = today - timedelta(days=HISTORY_DAYS)
    end_day = today - timedelta(days=1)
    day_keys = [(start_day + timedelta(days=offset)).isoformat() for offset in range(HISTORY_DAYS)]
    window_start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=UTC)
    return today.isoformat(), start_day.isoformat(), end_day.isoformat(), day_keys, window_start_dt


def _unknown_history_days(day_keys: list[str]) -> list[dict[str, Any]]:
    return [{"date": day, "covered": False, "issues_closed": None, "prs_merged": None} for day in day_keys]


def _history_repository(
    repo: FleetRepo,
    *,
    now: datetime,
    day_keys: list[str],
    window_start_dt: datetime,
    confirmed: Confirmed = frozenset(),
) -> dict[str, Any]:
    slug, private = _resolve(repo, confirmed)
    entry: dict[str, Any] = {
        "key": repo.key,
        "name": None if private else repo.local_name,
        "repository": None,
        "private": private,
        "status": "unknown",
        "reason": None,
        "observed_at": now.astimezone(UTC).isoformat(),
        "rest_reads": 0,
        "covered": False,
        "days": _unknown_history_days(day_keys),
        "landed_status": "withheld" if private else "unknown",
        "landed_recently": [],
        "landed_24h_total": None,
    }
    deadline = time.monotonic() + HISTORY_REPOSITORY_TIMEOUT_SECONDS
    if slug is None:
        return {**entry, "reason": "repository_resolution_failed"}
    if not private:
        entry["repository"] = slug
    since_iso = window_start_dt.isoformat().replace("+00:00", "Z")
    try:
        rows, complete = _read_pages(
            f"repos/{slug}/issues?state=closed&since={since_iso}&sort=updated&direction=desc&per_page=100",
            deadline=deadline,
            stats=entry,
            max_pages=HISTORY_MAX_PAGES,
            timeout_seconds=HISTORY_REPOSITORY_TIMEOUT_SECONDS,
            page_timeout_seconds=HISTORY_PAGE_TIMEOUT_SECONDS,
        )
    except GitHubRestRateLimited:
        return {**entry, "reason": GitHubRestRateLimited.code}
    except (GitHubRestTimeout, TimeoutError):
        return {**entry, "reason": "github_timeout"}
    except _StaleMilestonePages:
        return {**entry, "reason": "github_stale_snapshot"}
    except ValueError:
        return {**entry, "reason": "invalid_history_source"}
    except GitHubRestError as exc:
        if exc.status is None and exc.args == ("invalid GitHub JSON",):
            return {**entry, "reason": "invalid_history_source"}
        reason = {
            401: "github_authentication_failed",
            403: "github_permission_denied",
            404: "github_not_found",
            408: "github_timeout",
            429: GitHubRestRateLimited.code,
            504: "github_timeout",
        }.get(exc.status or 0, "github_unavailable")
        return {**entry, "reason": reason}
    except OSError:
        return {**entry, "reason": "github_unavailable"}

    # Coverage is earned: a day counts as covered only when paging finished inside cap and deadline.
    if not complete:
        return {**entry, "status": "partial", "reason": "history_page_limit"}

    issues_by_day = {day: 0 for day in day_keys}
    prs_by_day = {day: 0 for day in day_keys}
    day_set = set(day_keys)
    cutoff_24h = now.astimezone(UTC) - LANDED_24H_WINDOW
    landed_24h_total = 0
    seen_numbers: set[int] = set()
    merges: list[tuple[datetime, int, dict[str, Any]]] = []
    # Closures per milestone an issue is in now, by day; None once a row's milestone cannot be read.
    by_milestone: dict[int, dict[str, int]] | None = {}

    for row in rows:
        row_number = _count(row.get("number"))
        if row_number:
            if row_number in seen_numbers:
                continue
            seen_numbers.add(row_number)
        if "pull_request" in row:
            pr_info = row["pull_request"]
            if not isinstance(pr_info, dict) or "merged_at" not in pr_info:
                return {**entry, "status": "unknown", "reason": "invalid_history_source"}
            raw_merged = pr_info["merged_at"]
            if raw_merged is None:
                # Closed-unmerged pull requests are excluded from both daily series and landed list.
                continue
            merged_dt = _parse_utc_timestamp(raw_merged)
            if merged_dt is None:
                return {**entry, "status": "unknown", "reason": "invalid_timestamps"}
            day_str = merged_dt.date().isoformat()
            if day_str in day_set:
                prs_by_day[day_str] += 1
            if merged_dt >= cutoff_24h:
                landed_24h_total += 1
            if not private and merged_dt >= window_start_dt:
                if not row_number:
                    return {**entry, "status": "unknown", "reason": "invalid_history_source"}
                merges.append((
                    merged_dt,
                    row_number,
                    {
                        "number": row_number,
                        "title": _text(row.get("title")),
                        "url": f"https://github.com/{slug}/pull/{row_number}",
                        "merged_at": merged_dt.isoformat().replace("+00:00", "Z"),
                    },
                ))
        else:
            if row.get("state") != "closed":
                continue
            closed_dt = _parse_utc_timestamp(row.get("closed_at"))
            if closed_dt is None:
                return {**entry, "status": "unknown", "reason": "invalid_timestamps"}
            day_str = closed_dt.date().isoformat()
            if day_str in day_set:
                issues_by_day[day_str] += 1
                milestone = row.get("milestone")
                if milestone is not None and by_milestone is not None:
                    number = _count(milestone.get("number")) if isinstance(milestone, dict) else None
                    if not number:
                        by_milestone = None
                        continue
                    counts = by_milestone.setdefault(number, {})
                    counts[day_str] = counts.get(day_str, 0) + 1

    entry["days"] = [
        {"date": day, "covered": True, "issues_closed": issues_by_day[day], "prs_merged": prs_by_day[day]}
        for day in day_keys
    ]
    entry["covered"] = True
    entry["status"] = "ok"
    entry["reason"] = None
    entry["landed_24h_total"] = landed_24h_total
    if private:
        entry["landed_status"] = "withheld"
        entry["landed_recently"] = []
    else:
        # Internal: the goal status reads it; _history_with_age drops it from every served row.
        entry["_milestone_days"] = by_milestone
        merges.sort(key=lambda item: (item[0], item[1]), reverse=True)
        recent_24h = [item[2] for item in merges if item[0] >= cutoff_24h]
        if len(recent_24h) >= LANDED_RECENTLY_LIMIT:
            entry["landed_recently"] = recent_24h[:LANDED_RECENTLY_MAX]
        else:
            entry["landed_recently"] = [item[2] for item in merges[:LANDED_RECENTLY_LIMIT]]
        entry["landed_status"] = "ok"
    return entry


def collect_history(*, confirmed: Confirmed = frozenset()) -> dict[str, Any]:
    """One bounded closed-issues read per repository for 14-day UTC counts and recent public merges."""
    now = _utc_now()
    observed_at = now.isoformat()
    utc_day, window_start, window_end, day_keys, window_start_dt = _history_window(now)
    base = {
        "observed_at": observed_at,
        "utc_day": utc_day,
        "window_days": HISTORY_DAYS,
        "window_start": window_start,
        "window_end": window_end,
        "_confirmed_public_pairs": confirmed,
        "limitations": ["reopened_issues_not_tracked"],
    }
    try:
        repos = list(load_fleet_repos().values())
    except FleetRepoError:
        return {**base, "status": "unknown", "reason": "registry_unavailable", "repositories": []}
    if not repos:
        return {**base, "status": "ok", "reason": None, "repositories": []}
    with ThreadPoolExecutor(max_workers=min(8, len(repos))) as pool:
        rows = list(pool.map(
            lambda repo: _history_repository(
                repo,
                now=now,
                day_keys=day_keys,
                window_start_dt=window_start_dt,
                confirmed=confirmed,
            ),
            repos,
        ))
    return {
        **base,
        "status": "ok" if all(row["status"] == "ok" for row in rows) else "partial",
        "reason": None,
        "repositories": rows,
    }


def _redact_milestone_row(row: dict[str, Any], *, confirmed: Confirmed) -> dict[str, Any]:
    if not _row_is_private(row, confirmed):
        return row
    milestones = [
        {
            **item,
            "number": None,
            "title": None,
            "description_first_line": None,
            "due_on": None,
            "issues_status": "withheld",
            "issues": [],
        }
        for item in (row.get("milestones") or [])
        if isinstance(item, dict)
    ]
    return {
        **row,
        "name": None,
        "repository": None,
        "private": True,
        "milestones": milestones,
    }


def _redact_history_row(row: dict[str, Any], *, confirmed: Confirmed) -> dict[str, Any]:
    if not _row_is_private(row, confirmed):
        return row
    return {
        **row,
        "name": None,
        "repository": None,
        "private": True,
        "landed_status": "withheld",
        "landed_recently": [],
    }


def _history_needs_refresh(
    stored: tuple[object, float] | None,
    *,
    today_utc: str,
    confirmed: Confirmed = frozenset(),
) -> bool:
    if stored is None:
        return True
    payload, age = stored
    if age >= HISTORY_REFRESH_SECONDS:
        return True
    if not isinstance(payload, dict) or payload.get("utc_day") != today_utc:
        return True
    return _has_uncollected_public_pairs(payload, confirmed)


def _history_with_age(
    snapshot: dict[str, Any] | None,
    *,
    now: datetime,
    confirmed: Confirmed,
) -> dict[str, Any]:
    utc_day, window_start, window_end, _day_keys, _window_start_dt = _history_window(now)
    if snapshot is None:
        return {
            "status": "pending",
            "reason": None,
            "observed_at": None,
            "age_seconds": None,
            "refresh_seconds": HISTORY_REFRESH_SECONDS,
            "stale_after_seconds": HISTORY_FRESHNESS_BOUND_SECONDS,
            "freshness": HISTORY_FRESHNESS,
            "stale": False,
            "utc_day": utc_day,
            "window_days": HISTORY_DAYS,
            "window_start": window_start,
            "window_end": window_end,
            "limitations": ["reopened_issues_not_tracked"],
            "repositories": [],
        }
    now_ts = now.timestamp()

    def age(observed: str) -> float:
        return round(max(0.0, now_ts - datetime.fromisoformat(observed).timestamp()), 1)

    snap_age = age(snapshot["observed_at"])
    day_changed = snapshot.get("utc_day") != utc_day
    snap_stale = snap_age > HISTORY_FRESHNESS_BOUND_SECONDS or day_changed
    repos = []
    for raw_row in snapshot.get("repositories") or []:
        row = {k: v for k, v in _redact_history_row(raw_row, confirmed=confirmed).items() if k != "_milestone_days"}
        row_age = age(row["observed_at"])
        repos.append({
            **row,
            "age_seconds": row_age,
            "stale": row_age > HISTORY_FRESHNESS_BOUND_SECONDS or day_changed,
        })
    return {
        **{k: v for k, v in snapshot.items() if k != "_confirmed_public_pairs"},
        "age_seconds": snap_age,
        "refresh_seconds": HISTORY_REFRESH_SECONDS,
        "stale_after_seconds": HISTORY_FRESHNESS_BOUND_SECONDS,
        "freshness": HISTORY_FRESHNESS,
        "stale": snap_stale,
        "repositories": repos,
    }


def _with_age(
    snapshot: dict[str, Any],
    *,
    history: dict[str, Any],
    confirmed: Confirmed = frozenset(),
) -> dict[str, Any]:
    now_ts = _utc_now().timestamp()

    def age(observed: str) -> float:
        return round(max(0.0, now_ts - datetime.fromisoformat(observed).timestamp()), 1)

    repos = []
    for raw_row in snapshot["repositories"]:
        row = _redact_milestone_row(raw_row, confirmed=confirmed)
        row_age = age(row["observed_at"])
        repos.append({
            **row,
            "age_seconds": row_age,
            "stale": row_age > FRESHNESS_BOUND_SECONDS,
        })
    snap_age = age(snapshot["observed_at"])
    return {
        **{k: v for k, v in snapshot.items() if k != "_confirmed_public_pairs"},
        "response_schema_version": "milestones.v1",
        "age_seconds": snap_age,
        "refresh_seconds": REFRESH_SECONDS,
        "freshness": FRESHNESS,
        "stale": snap_age > FRESHNESS_BOUND_SECONDS,
        "repositories": repos,
        "history": history,
    }


def _schedule_milestones(ctx: MonitorContext, stored: tuple[object, float] | None, confirmed: Confirmed) -> None:
    """One background collection when the snapshot expired or a pair became public it did not collect."""
    if stored is None or stored[1] >= REFRESH_SECONDS or _has_uncollected_public_pairs(stored[0], confirmed):
        schedule_cache_refresh(ctx_scoped_ttl_key(ctx, "milestones"), REFRESH_SECONDS,
                               lambda: collect_milestones(confirmed=_confirmed(ctx)))


def _schedule_history(
    ctx: MonitorContext,
    history_stored: tuple[object, float] | None,
    *,
    today_utc: str,
    confirmed: Confirmed,
) -> None:
    """One background history collection when expired, missing, UTC day rolled, or a pair became public."""
    if _history_needs_refresh(history_stored, today_utc=today_utc, confirmed=confirmed):
        schedule_cache_refresh(
            ctx_scoped_ttl_key(ctx, "milestones_history"),
            HISTORY_REFRESH_SECONDS,
            lambda: collect_history(confirmed=_confirmed(ctx)),
        )


def warm_milestones(ctx: MonitorContext) -> None:
    """The scheduled warmer's milestone step: refreshes milestones and hourly history under the same rules as a page read."""
    today_utc = _utc_now().astimezone(UTC).date().isoformat()
    confirmed = _confirmed(ctx)
    _schedule_milestones(ctx, cache_get_stored(ctx_scoped_ttl_key(ctx, "milestones")), confirmed)
    _schedule_history(ctx, cache_get_stored(ctx_scoped_ttl_key(ctx, "milestones_history")), today_utc=today_utc, confirmed=confirmed)


def stored_milestones(ctx: MonitorContext, *, schedule_refresh: bool = True) -> dict[str, Any]:
    """The milestones payload, redacted at serving time by the current public pairs.

    ``schedule_refresh`` False is a cache-only read: it never starts a GitHub collection.
    """
    now = _utc_now()
    today_utc = now.astimezone(UTC).date().isoformat()
    confirmed = _confirmed(ctx)

    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "milestones"))
    history_stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "milestones_history"))
    if schedule_refresh:
        _schedule_milestones(ctx, stored, confirmed)
        _schedule_history(ctx, history_stored, today_utc=today_utc, confirmed=confirmed)

    history_payload = _history_with_age(
        cast(dict[str, Any], history_stored[0]) if history_stored is not None else None,
        now=now,
        confirmed=confirmed,
    )
    if stored is None:
        return {"status": "pending", "repositories": [], "freshness": FRESHNESS, "history": history_payload}
    return _with_age(cast(dict[str, Any], stored[0]), history=history_payload, confirmed=confirmed)


def monitor_view(ctx: MonitorContext, payload: dict[str, Any]) -> dict[str, Any]:
    """The Projects page's form of :func:`stored_milestones`; reads stored collections only."""
    monitor = monitor_projects()
    observed = monitor.repository_rows(payload["repositories"], "milestones")
    observed_by_key = {row["monitor_key"]: row for row in observed if "monitor_key" in row}
    named = [
        observed_by_key.get(project.key, {
            "key": project.key, "monitor_key": project.key, "name": project.name, "private": False,
            "status": "unknown", "reason": "milestone_source_unavailable", "milestones": [],
        })
        for project in monitor.named.values()
    ]
    history = payload["history"]
    stored_history = cache_get_stored(ctx_scoped_ttl_key(ctx, "milestones_history"))
    return {
        **payload, "monitor": monitor.catalog(),
        "repositories": named + [row for row in observed if "monitor_key" not in row],
        "history": {**history, "repositories": monitor.repository_rows(history["repositories"], "milestones")},
        "project_status": project_status(
            ctx, payload, stored_history[0] if stored_history is not None else None, monitor, now=_utc_now(),
            goal_bound_s=FRESHNESS_BOUND_SECONDS, history_bound_s=HISTORY_FRESHNESS_BOUND_SECONDS,
        ),
    }


@router.get("")
def milestones(ctx: MonitorContext = Depends(get_ctx), view: str | None = None) -> JSONResponse:
    """Open milestones with their issue progress and a 14-day history key.

    Serve one snapshot and its hourly history key, refreshing off-loop via single-flight TTL caches.
    """
    payload = stored_milestones(ctx)
    if view == "monitor":
        payload = monitor_view(ctx, payload)
    if payload["status"] == "pending":
        return JSONResponse(
            payload,
            headers={**snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True), "Retry-After": "3"},
        )
    headers = snapshot_headers(
        payload["age_seconds"], FRESHNESS_BOUND_SECONDS,
        stale=payload["stale"], unavailable=payload["status"] != "ok",
    )
    if view == "monitor":
        headers["X-Snapshot-Served-At"] = isoformat_z(_utc_now())
    return JSONResponse(payload, headers=headers)
