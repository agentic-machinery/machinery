"""One project's goal, done, in progress, blocked and pace, from collections the Monitor already stores.

Nothing here reads GitHub. Every reading carries its own value, state, reason, observation time,
source and expiry; past the expiry :func:`expire` (and the page) withdraws the value, so a stale
reading never shows a number.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

from . import git_hygiene_router as prs
from . import goatcounter_prometheus, lesson_acceptance, planning
from .config import MonitorProjects
from .monitor_context import MonitorContext
from .panel_values import mapping, parse_iso_datetime
from .snapshot_store import VISIBILITY_FRESHNESS_BOUND_S
from .state_helpers import cache_get_stored, cache_set, ctx_scoped_ttl_key

SCHEMA_VERSION = "project-status.v1"
GOAL_MARKER = "Goal:"
PACE_DAYS = 14
_STALE_REASON = "reading_expired"


def goal_text(description_first_line: object) -> str | None:
    """The goal a milestone's first description line states, "" when it states none, None when unmarked."""
    line = description_first_line.lstrip() if isinstance(description_first_line, str) else ""
    return line.removeprefix(GOAL_MARKER).strip() if line.startswith(GOAL_MARKER) else None


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


class _Readings:
    """Builds readings at one moment; none outlives the snapshot that carries it, or ``goal`` when given."""

    def __init__(self, now: datetime, goal: Mapping[str, Any] | None = None) -> None:
        self.now = now
        end = now + timedelta(seconds=VISIBILITY_FRESHNESS_BOUND_S)
        self.end = min(end, parse_iso_datetime(goal["expires_at"]) or now) if goal else end

    def missing(self, source: str, reason: str, *, state: str = "unknown", observed: object = None) -> dict[str, Any]:
        seen = parse_iso_datetime(observed) if isinstance(observed, str) else None
        return {"value": None, "state": state, "reason": reason, "observed_at": _iso(seen) if seen else None,
                "expires_at": None, "source": source}

    def ok(
        self, source: str, value: object, clocks: list[tuple[object, float]], *, until: datetime | None = None,
    ) -> dict[str, Any]:
        """A value as old as its oldest source clock, or a stale reading when any bound has passed."""
        seen = []
        for observed, bound_s in clocks:
            at = parse_iso_datetime(observed) if isinstance(observed, str) else None
            if at is None or at.tzinfo is None:
                return self.missing(source, "observation_time_unknown")
            seen.append((at, at + timedelta(seconds=bound_s)))
        expires = min([self.end, *(end for _, end in seen), *([until] if until else [])])
        reading = {"value": value, "state": "ok", "reason": None, "observed_at": _iso(min(at for at, _ in seen)),
                   "expires_at": _iso(expires), "source": source}
        return _expired(reading, self.now)


def _expired(reading: dict[str, Any], now: datetime) -> dict[str, Any]:
    end = parse_iso_datetime(reading["expires_at"]) if isinstance(reading.get("expires_at"), str) else None
    if reading.get("state") != "ok" or (end is not None and now <= end):
        return reading
    return {**reading, "value": None, "state": "stale", "reason": _STALE_REASON}


def expire(status: object, now: datetime) -> tuple[Any, bool]:
    """``status`` with every reading past its expiry withdrawn, and whether any was."""
    if isinstance(status, list):
        pairs = [expire(item, now) for item in status]
        return [item for item, _ in pairs], any(changed for _, changed in pairs)
    if not isinstance(status, dict):
        return status, False
    if "expires_at" in status:
        reading = _expired(status, now)
        return reading, reading is not status
    parts = {key: expire(value, now) for key, value in status.items()}
    return {key: value for key, (value, _) in parts.items()}, any(changed for _, changed in parts.values())


def _row(payload: object, key: str) -> dict[str, Any]:
    rows = mapping(payload).get("repositories")
    return next((row for row in rows if isinstance(row, dict) and row.get("key") == key), {}) if isinstance(rows, list) else {}


def _goal(row: dict[str, Any], at: _Readings, bound_s: float) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The goal reading, and the milestone it names while that reading is current."""
    source, observed = "github_milestones", row.get("observed_at")
    if row.get("status") not in {"ok", "partial"}:
        return at.missing(source, row.get("reason") or "milestones_unavailable", observed=observed), None
    if row["status"] == "partial":
        return at.missing(source, row.get("reason") or "milestones_incomplete", state="partial", observed=observed), None
    marked = [(item, text) for item in row["milestones"]
              if (text := goal_text(item.get("description_first_line"))) is not None]
    if len(marked) != 1:
        return at.missing(source, "goal_ambiguous" if marked else "goal_not_marked", observed=observed), None
    item, text = marked[0]
    if not text:
        return at.missing(source, "goal_text_empty", observed=observed), None
    reading = at.ok(source, {
        "number": item["number"], "title": item["title"], "text": text,
        "url": f"https://github.com/{row['repository']}/milestone/{item['number']}",
    }, [(observed, bound_s)])
    return reading, item if reading["state"] == "ok" else None


def _done(row: dict[str, Any], observed: object, number: int, at: _Readings) -> dict[str, Any]:
    source = "github_fleet_query"
    if row.get("status") != "ok":
        return at.missing(source, row.get("reason") or "fleet_query_unavailable", observed=observed)
    totals = mapping(row.get("_milestone_issues")).get(number)  # type: ignore[call-overload]
    if totals is None:
        return at.missing(source, "goal_issue_totals_unavailable", observed=observed)
    opened, closed = totals
    return at.ok(source, {"closed": closed, "total": opened + closed},
                 [(observed, prs.PULL_REQUESTS_FRESHNESS_BOUND_S)])


def _blocked(
    ctx: MonitorContext, row: dict[str, Any], goal: dict[str, Any], done: dict[str, Any], at: _Readings, bound_s: float,
) -> dict[str, Any]:
    source, slug = "planning_dependencies", str(row["repository"]).lower()
    stored = planning.stored_issues(ctx)
    if stored is None:
        return at.missing(source, "planning_unavailable")
    snap, _age = stored
    if slug not in snap.public or slug not in snap.complete_repos:
        return at.missing(source, "planning_incomplete", observed=snap.observed_at)
    numbers = {issue["number"] for issue in goal["issues"]}
    totals = done["value"]
    if any((slug, value) not in snap.issues for value in numbers) or (
            totals is not None and totals["total"] - totals["closed"] != len(numbers)):
        # One source saw an issue open, close or move that another did not.
        return at.missing(source, "source_snapshots_differ", observed=snap.observed_at)
    blocked, unsettled = planning.blocked_among(snap, slug, numbers)
    if unsettled:
        return at.missing(source, "goal_dependencies_unresolved", observed=snap.observed_at)
    return at.ok(source, blocked, [(snap.observed_at, planning.ISSUE_STALE_S), (row.get("observed_at"), bound_s)])


def _pace(history: object, key: str, slug: object, number: int, at: _Readings, bound_s: float) -> dict[str, Any]:
    source, row = "github_closed_issues", _row(history, key)
    observed = row.get("observed_at")
    if not row or row.get("private") is not False or row.get("repository") != slug:
        return at.missing(source, "history_unavailable")
    today = at.now.astimezone(UTC).date()
    if mapping(history).get("utc_day") != today.isoformat():
        return at.missing(source, "utc_day_changed", state="stale", observed=observed)
    days = row.get("days") or []
    expected = [(today - timedelta(days=back)).isoformat() for back in range(PACE_DAYS, 0, -1)]
    if row.get("status") != "ok" or [day["date"] for day in days if day["covered"]] != expected:
        return at.missing(source, row.get("reason") or "history_days_uncovered",
                          state="partial" if row.get("status") == "partial" else "unknown", observed=observed)
    by_milestone = row.get("_milestone_days")
    if not isinstance(by_milestone, dict):
        return at.missing(source, "closed_issue_milestones_unreadable", observed=observed)
    counts = [mapping(by_milestone.get(number)).get(day, 0) for day in expected]
    half = PACE_DAYS // 2
    midnight = datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=1)
    return at.ok(source, {
        "closed": sum(counts), "earlier": sum(counts[:half]), "recent": sum(counts[half:]),
        "window_start": expected[0], "window_end": expected[-1],
    }, [(observed, bound_s)], until=midnight)


def _in_progress(ctx: MonitorContext, key: str, row: dict[str, Any], observed: object, at: _Readings) -> dict[str, Any]:
    bound_s = prs.PULL_REQUESTS_FRESHNESS_BOUND_S
    total = row.get("open_total")
    pulls = (at.ok("github_fleet_query", total, [(observed, bound_s)]) if row.get("status") == "ok" and type(total) is int
             else at.missing("github_fleet_query", row.get("reason") or "fleet_query_unavailable", observed=observed))
    reading = prs.live_worker_reading(ctx, cache_only=True)
    workers = at.missing("dispatcher_tasks", "worker_snapshot_not_live")
    if reading is not None:
        counts, age_s = reading
        live = _row(prs._with_live_workers({"repositories": [{"key": key}]}, counts), key).get("live_workers")
        if live is not None:
            workers = at.ok("dispatcher_tasks", live, [(_iso(at.now - timedelta(seconds=age_s)), prs.LIVE_WORKERS_MAX_AGE_S)])
    # The whole project: GitHub does not say which pull request or worker serves the goal.
    return {"scope": "project", "open_pull_requests": pulls, "live_workers": workers}


def refresh_visitors(ctx: MonitorContext, *, now: datetime | None = None) -> None:
    """Snapshot prep only. Replace both sites together, including gaps after a failed read."""
    now = now or datetime.now(UTC)
    history = goatcounter_prometheus.visitor_history(now)
    cache_set(ctx_scoped_ttl_key(ctx, "visitor_history"), {"observed_at": _iso(now), "history": history})


def _visitors(stored: dict[str, Any], key: str, at: _Readings) -> dict[str, Any]:
    source, observed = "goatcounter_history", stored.get("observed_at")
    counts = mapping(stored.get("history")).get(key)
    if not counts:
        return at.missing(source, "visitor_history_unavailable", observed=observed)
    midnight = at.now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if not isinstance(observed, str) or observed[:10] != midnight.date().isoformat():
        return at.missing(source, "utc_day_changed", state="stale", observed=observed)
    days = goatcounter_prometheus.visitor_days(midnight).values()
    tomorrow = midnight + timedelta(days=1)  # not-a-parameter: the window rolls at UTC midnight
    return at.ok(source, [{"date": day, "count": counts.get(day)} for day in days],
                 [(observed, VISIBILITY_FRESHNESS_BOUND_S)], until=tomorrow)


def _lessons(ctx: MonitorContext, at: _Readings) -> dict[str, Any]:
    source, stored = "kubedojo_lesson_report", lesson_acceptance.stored(ctx)
    if stored.get("value") is None:
        return at.missing(source, stored.get("reason") or "lesson_report_not_read", observed=stored.get("observed_at"))
    return at.ok(source, stored["value"], [(stored.get("observed_at"), lesson_acceptance.settings()["stale_after_s"])])


def _withheld(at: _Readings) -> dict[str, Any]:
    def held(source: str) -> dict[str, Any]:
        return at.missing(source, "public_visibility_unconfirmed", state="withheld")

    return {
        "goal": held("github_milestones"), "done": held("github_fleet_query"),
        "in_progress": {"scope": "project", "open_pull_requests": held("github_fleet_query"),
                        "live_workers": held("dispatcher_tasks")},
        "blocked": held("planning_dependencies"), "pace": held("github_closed_issues"),
    }


def project_status(
    ctx: MonitorContext, milestones: Mapping[str, Any], history: object, monitor: MonitorProjects, *,
    now: datetime, goal_bound_s: float, history_bound_s: float,
) -> dict[str, Any]:
    """The ``project-status.v1`` record of each project that shows a goal status.

    ``milestones`` is the payload as served now, already redacted. ``history`` is the stored history
    collection with its internal per-milestone counts; both are read for a confirmed public row only.
    """
    at = _Readings(now)
    try:
        registry = load_fleet_repos()
    except FleetRepoError:
        registry = {}
    goal_keys = prs.goal_status_keys(registry)
    fleet, private = prs.stored_goal_fleet(ctx)
    observed = fleet.get("observed_at")
    visitors = cache_get_stored(ctx_scoped_ttl_key(ctx, "visitor_history"))
    projects = []
    for key, project in monitor.named.items():
        if key not in goal_keys or key in private:
            continue
        row, fleet_row = _row(milestones, key), _row(fleet, key)
        if (not row or row.get("private") is not False or fleet_row.get("private") is not False
                or row.get("repository") != fleet_row.get("repository")):
            readings = _withheld(at)
        else:
            goal, item = _goal(row, at, goal_bound_s)
            if item is None:
                done, blocked, pace = (at.missing(source, "goal_unknown") for source in (
                    "github_fleet_query", "planning_dependencies", "github_closed_issues"))
            else:
                of_goal = _Readings(now, goal)  # They describe the goal, so they end with it.
                done = _done(fleet_row, observed, item["number"], of_goal)
                blocked = _blocked(ctx, row, item, done, of_goal, goal_bound_s)
                pace = _pace(history, key, row["repository"], item["number"], of_goal, history_bound_s)
            readings = {"goal": goal, "done": done, "in_progress": _in_progress(ctx, key, fleet_row, observed, at),
                        "blocked": blocked, "pace": pace}
            if project.key in goatcounter_prometheus.VISITOR_PROJECTS.values():
                readings["visitors"] = _visitors(mapping(visitors[0]) if visitors else {}, project.key, at)
            if key == lesson_acceptance.PROJECT_KEY:
                readings["lessons"] = _lessons(ctx, at)
        projects.append({"project_key": project.key, "name": project.name, **readings})
    return {"schema_version": SCHEMA_VERSION, "generated_at": _iso(now), "projects": projects}
