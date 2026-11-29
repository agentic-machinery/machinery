"""Cached GitHub milestone summaries, open issue progress, and bounded 14-day history for the fleet."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from lu_machinery.github_rest_cache import GitHubRestError, GitHubRestTimeout, shared_cache
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    FleetRepoError,
    load_fleet_repos,
    resolve_active_fleet_repo,
)

from .git_hygiene_router import PULL_REQUESTS_FRESHNESS_BOUND_S
from .monitor_context import MonitorContext, get_ctx
from .opsec_sanitize import sanitize_text
from .panel_values import snapshot_headers, timestamp
from .state_helpers import cache_get_stored, ctx_scoped_ttl_key, schedule_cache_refresh

router = APIRouter()
REFRESH_SECONDS = 300.0
REPOSITORY_TIMEOUT_SECONDS = 20.0
MAX_PAGES = 20
FRESHNESS = "Refreshes every 5 minutes while this page is open; healthy data is at most 7 minutes old. Older data and failures are marked."
FRESHNESS_BOUND_SECONDS = 420.0

HISTORY_DAYS = 14
HISTORY_REFRESH_SECONDS = 3600.0
HISTORY_FRESHNESS_BOUND_SECONDS = 5400.0
HISTORY_REPOSITORY_TIMEOUT_SECONDS = 20.0
HISTORY_MAX_PAGES = 20
LANDED_RECENTLY_LIMIT = 3
HISTORY_FRESHNESS = (
    "Refreshes at most hourly or at the UTC day change; covers the last 14 completed UTC days. "
    "Reopened issues are not tracked."
)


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


def _pr_snapshot_privacy(ctx: MonitorContext | None) -> tuple[dict[str, bool], bool]:
    """Read repository privacy from the cached PR snapshot without making any network call.

    Returns ``(private_by_key, all_private)``. Missing, expired, or unreadable PR privacy
    evidence fails closed (``({}, True)``) so repository details are never released without
    a fresh, explicit public confirmation.
    """
    if ctx is None:
        return {}, True
    try:
        tasks_dir = (ctx.roots.batch_state_dir / "tasks").resolve()
    except (OSError, RuntimeError):
        return {}, True
    pr_key = ctx_scoped_ttl_key(ctx, "git", "pull-requests", tasks_dir)
    stored = cache_get_stored(pr_key)
    if stored is None:
        return {}, True
    payload, age = stored
    if age > PULL_REQUESTS_FRESHNESS_BOUND_S:
        return {}, True
    if not isinstance(payload, dict):
        return {}, True
    repos = payload.get("repositories")
    if not isinstance(repos, list) or (payload.get("status") != "ok" and not repos):
        return {}, True
    by_key: dict[str, bool] = {}
    for row in repos:
        if not isinstance(row, dict):
            continue
        key = row.get("key")
        if isinstance(key, str) and key:
            by_key[key] = row.get("status") != "ok" or row.get("private") is not False
    return by_key, False


def _repo_is_private(repo: FleetRepo, pr_privacy: tuple[dict[str, bool], bool] | None = None) -> bool:
    """Treat a repository as private unless both registry role/visibility and a fresh PR snapshot confirm public."""
    if not repo.role.startswith("public-"):
        return True
    if repo.visibility is not None and repo.visibility != "public":
        return True
    if pr_privacy is None:
        return True
    by_key, all_private = pr_privacy
    return all_private or by_key.get(repo.key, True)


def _row_is_private(row: dict[str, Any], pr_privacy: tuple[dict[str, bool], bool] | None) -> bool:
    if row.get("private") is not False:
        return True
    if pr_privacy is None:
        return True
    by_key, all_private = pr_privacy
    key = row.get("key")
    return all_private or not isinstance(key, str) or by_key.get(key, True)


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
) -> tuple[list[dict[str, Any]], bool]:
    """Walk conditional collection pages; hitting the ceiling is explicit partial data."""
    rows = []
    cache = shared_cache()
    for _ in range(max_pages):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitHubRestTimeout(timeout_seconds)
        stats["rest_reads"] += 1
        result = cache.get_json(path, timeout=min(5.0, remaining))
        if result.status == 404 or not isinstance(result.body, list) or result.stale:
            raise GitHubRestError("milestone source unavailable")
        if any(not isinstance(row, dict) for row in result.body):
            raise GitHubRestError("invalid milestone source")
        rows.extend(result.body)
        if not result.link_next:
            return rows, True
        path = result.link_next
    return rows, False


def _repository(repo: FleetRepo, *, pr_privacy: tuple[dict[str, bool], bool] | None = None) -> dict[str, Any]:
    observed_at = _utc_now().isoformat()
    private = _repo_is_private(repo, pr_privacy)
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
    try:
        slug = resolve_active_fleet_repo(repo.key, repos={repo.key: repo}).active_github
    except FleetRepoError:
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


def _confirmed_public_keys(pr_privacy: tuple[dict[str, bool], bool] | None) -> frozenset[str]:
    if pr_privacy is None or pr_privacy[1]:
        return frozenset()
    return frozenset(key for key, is_private in pr_privacy[0].items() if not is_private)


def _has_uncollected_public_keys(
    snapshot: object,
    pr_privacy: tuple[dict[str, bool], bool],
) -> bool:
    current_public = _confirmed_public_keys(pr_privacy)
    if not current_public or not isinstance(snapshot, dict):
        return False
    collected_public = snapshot.get("_confirmed_public_keys")
    if not isinstance(collected_public, frozenset):
        return True
    return bool(current_public - collected_public)


def collect_milestones(*, pr_privacy: tuple[dict[str, bool], bool] | None = None) -> dict[str, Any]:
    """One collector for the live registry; failures never become zero milestones."""
    observed_at = _utc_now().isoformat()
    confirmed_public = _confirmed_public_keys(pr_privacy)
    try:
        repos = list(load_fleet_repos().values())
    except FleetRepoError:
        return {
            "status": "unknown",
            "reason": "registry_unavailable",
            "observed_at": observed_at,
            "_confirmed_public_keys": confirmed_public,
            "repositories": [],
        }
    if not repos:
        return {
            "status": "ok",
            "observed_at": observed_at,
            "_confirmed_public_keys": confirmed_public,
            "repositories": [],
        }
    with ThreadPoolExecutor(max_workers=min(8, len(repos))) as pool:
        rows = list(pool.map(lambda repo: _repository(repo, pr_privacy=pr_privacy), repos))
    return {
        "status": "ok" if all(row["status"] == "ok" for row in rows) else "partial",
        "observed_at": observed_at,
        "_confirmed_public_keys": confirmed_public,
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
    pr_privacy: tuple[dict[str, bool], bool] | None = None,
) -> dict[str, Any]:
    private = _repo_is_private(repo, pr_privacy)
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
    }
    deadline = time.monotonic() + HISTORY_REPOSITORY_TIMEOUT_SECONDS
    try:
        slug = resolve_active_fleet_repo(repo.key, repos={repo.key: repo}).active_github
    except FleetRepoError:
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
        )
    except (GitHubRestError, GitHubRestTimeout, OSError, ValueError):
        return {**entry, "status": "unknown", "reason": "github_unavailable"}

    # Coverage is earned: a day counts as covered only when paging finished inside cap and deadline.
    if not complete:
        return {**entry, "status": "partial", "reason": "history_page_limit"}

    issues_by_day = {day: 0 for day in day_keys}
    prs_by_day = {day: 0 for day in day_keys}
    day_set = set(day_keys)
    merges: list[tuple[datetime, int, dict[str, Any]]] = []

    for row in rows:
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
            if not private and merged_dt >= window_start_dt:
                number = _count(row.get("number"))
                if not number:
                    return {**entry, "status": "unknown", "reason": "invalid_history_source"}
                merges.append((
                    merged_dt,
                    number,
                    {
                        "number": number,
                        "title": _text(row.get("title")),
                        "url": f"https://github.com/{slug}/pull/{number}",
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

    entry["days"] = [
        {"date": day, "covered": True, "issues_closed": issues_by_day[day], "prs_merged": prs_by_day[day]}
        for day in day_keys
    ]
    entry["covered"] = True
    entry["status"] = "ok"
    entry["reason"] = None
    if private:
        entry["landed_status"] = "withheld"
        entry["landed_recently"] = []
    else:
        merges.sort(key=lambda item: (item[0], item[1]), reverse=True)
        entry["landed_status"] = "ok"
        entry["landed_recently"] = [item[2] for item in merges[:LANDED_RECENTLY_LIMIT]]
    return entry


def collect_history(*, pr_privacy: tuple[dict[str, bool], bool] | None = None) -> dict[str, Any]:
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
        "_confirmed_public_keys": _confirmed_public_keys(pr_privacy),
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
                pr_privacy=pr_privacy,
            ),
            repos,
        ))
    return {
        **base,
        "status": "ok" if all(row["status"] == "ok" for row in rows) else "partial",
        "reason": None,
        "repositories": rows,
    }


def _redact_milestone_row(row: dict[str, Any], *, pr_privacy: tuple[dict[str, bool], bool] | None) -> dict[str, Any]:
    if not _row_is_private(row, pr_privacy):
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


def _redact_history_row(row: dict[str, Any], *, pr_privacy: tuple[dict[str, bool], bool] | None) -> dict[str, Any]:
    if not _row_is_private(row, pr_privacy):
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
    pr_privacy: tuple[dict[str, bool], bool] = ({}, True),
) -> bool:
    if stored is None:
        return True
    payload, age = stored
    if age >= HISTORY_REFRESH_SECONDS:
        return True
    if not isinstance(payload, dict) or payload.get("utc_day") != today_utc:
        return True
    return _has_uncollected_public_keys(payload, pr_privacy)


def _history_with_age(
    snapshot: dict[str, Any] | None,
    *,
    now: datetime,
    pr_privacy: tuple[dict[str, bool], bool] | None,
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
        row = _redact_history_row(raw_row, pr_privacy=pr_privacy)
        row_age = age(row["observed_at"])
        repos.append({
            **row,
            "age_seconds": row_age,
            "stale": row_age > HISTORY_FRESHNESS_BOUND_SECONDS or day_changed,
        })
    return {
        **{k: v for k, v in snapshot.items() if k != "_confirmed_public_keys"},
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
    pr_privacy: tuple[dict[str, bool], bool] | None = None,
) -> dict[str, Any]:
    now_ts = _utc_now().timestamp()

    def age(observed: str) -> float:
        return round(max(0.0, now_ts - datetime.fromisoformat(observed).timestamp()), 1)

    repos = []
    for raw_row in snapshot["repositories"]:
        row = _redact_milestone_row(raw_row, pr_privacy=pr_privacy)
        row_age = age(row["observed_at"])
        repos.append({
            **row,
            "age_seconds": row_age,
            "stale": row_age > FRESHNESS_BOUND_SECONDS,
        })
    snap_age = age(snapshot["observed_at"])
    return {
        **{k: v for k, v in snapshot.items() if k != "_confirmed_public_keys"},
        "response_schema_version": "milestones.v1",
        "age_seconds": snap_age,
        "refresh_seconds": REFRESH_SECONDS,
        "freshness": FRESHNESS,
        "stale": snap_age > FRESHNESS_BOUND_SECONDS,
        "repositories": repos,
        "history": history,
    }


@router.get("")
def milestones(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Serve one snapshot and its hourly history key, refreshing off-loop via single-flight TTL caches."""
    now = _utc_now()
    today_utc = now.astimezone(UTC).date().isoformat()
    pr_privacy = _pr_snapshot_privacy(ctx)

    key = ctx_scoped_ttl_key(ctx, "milestones")
    stored = cache_get_stored(key)
    milestones_unconfirmed = stored is not None and _has_uncollected_public_keys(stored[0], pr_privacy)
    if stored is None or stored[1] >= REFRESH_SECONDS or milestones_unconfirmed:
        schedule_cache_refresh(key, REFRESH_SECONDS, lambda: collect_milestones(pr_privacy=_pr_snapshot_privacy(ctx)))

    history_key = ctx_scoped_ttl_key(ctx, "milestones_history")
    history_stored = cache_get_stored(history_key)
    if _history_needs_refresh(history_stored, today_utc=today_utc, pr_privacy=pr_privacy):
        schedule_cache_refresh(
            history_key,
            HISTORY_REFRESH_SECONDS,
            lambda: collect_history(pr_privacy=_pr_snapshot_privacy(ctx)),
        )

    history_payload = _history_with_age(
        cast(dict[str, Any], history_stored[0]) if history_stored is not None else None,
        now=now,
        pr_privacy=pr_privacy,
    )
    if stored is None:
        return JSONResponse(
            {"status": "pending", "repositories": [], "freshness": FRESHNESS, "history": history_payload},
            headers={**snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True), "Retry-After": "3"},
        )
    payload = _with_age(cast(dict[str, Any], stored[0]), history=history_payload, pr_privacy=pr_privacy)
    return JSONResponse(payload, headers=snapshot_headers(
        payload["age_seconds"], FRESHNESS_BOUND_SECONDS,
        stale=payload["stale"], unavailable=payload["status"] != "ok",
    ))
