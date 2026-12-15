"""Monitor steering snapshot: one bounded, public-safe picture for session start and the CTO cycle.

``build_packet`` (server side) projects the Monitor's stored readings into counts, enum states,
RFC 3339 UTC timestamps and freshly confirmed public references, never free text. It reads only
what is already stored: it starts no collection, sends nothing to GitHub and waits on nothing.
Every section carries its own ``observed_at`` and ``fresh``/``stale``/``unknown`` state.

``render_steering_text`` turns a packet into seat-sized text, and the command line fetches the
packet from the loopback Monitor and prints that text::

    "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat cto

The module imports only the standard library, so the command starts well inside the SessionStart
budget; the server readers are imported inside ``build_packet``. Every failure prints one
``MONITOR SNAPSHOT: unknown(reason=...)`` line, never nothing.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.common import json_depth

SCHEMA = "orient-steering.v1"
ROUTE = "/api/orient?lean=true&view=steering&cache_only=true"
MAX_PACKET_BYTES = 16_384
# Text budget per seat, in UTF-8 bytes. The seat changes layout and size only, never what is visible.
SEAT_BYTES = {"cto": 3000, "driver": 1500}
# Every typed fallback line plus its blank-line separator fits in this reserve (the longest is 58 B).
FALLBACK_RESERVE_BYTES = 64
DEFAULT_MONITOR = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_S = 1.4
POINTER = "pointer, not evidence: re-read before citing"
DRILL_DOWN = ("/api/milestones", "/api/fleet/model-stats/planning", "/api/git/pull-requests",
              "/api/state/owner-waits/v1", "/api/ops/v1/alerts", "/api/telemetry/v1/errors")
SECTIONS = ("planning", "milestones", "pull_requests", "workers", "owner_waits", "alerts", "pools", "telemetry")

# Allowlisted shapes. Anything else is dropped, so no reading can put prose or control text in context.
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}#M?[1-9][0-9]{0,15}", re.ASCII)
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}", re.ASCII)
_ALERT = re.compile(r"[A-Z][A-Za-z0-9]{0,63}", re.ASCII)
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", re.ASCII)
_STATES = frozenset({"fresh", "stale", "unknown"})
_FREE_RESET_REASONS = frozenset({"no_meter_inventory", "stale_meter_reading", "meter_reading_unavailable"})
_HEADROOM_PRIORITY = {"red": 0, "amber": 1, "green": 2, "runs_out": 2, "unknown": 2}
# Planning coverage keys that are not per-issue states. Every other key counts as a readiness gap
# unless it is a settled state below, so a state added later is a gap by default.
_COVERAGE_TOTALS = frozenset({"repositories_read", "repositories_total", "open_issues", "private_open_issues"})
_SETTLED_STATES = frozenset({"ready", "ready_now", "path_conflicts", "blocked"})
_GAP_SHORT = {"dependency_unknown": "dep_unk", "scope_unknown": "scope_unk", "worker_scope_unknown": "worker_unk",
              "scope_partial": "scope_partial"}
# Freshness bounds (seconds) for sections whose producer has no bound of its own in the reading.
OWNER_WAITS_FRESH_S = 90.0
TELEMETRY_FRESH_S = 300.0


def _map(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _ref(value: object) -> str | None:
    return value if isinstance(value, str) and _REF.fullmatch(value) else None


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 10**12 else None


def _pct(value: object) -> float | None:
    if type(value) not in (int, float) or not 0 <= value <= 1000:  # type: ignore[operator]
        return None
    return round(float(value), 1)  # type: ignore[arg-type]


def _stamp(value: object) -> str | None:
    """An RFC 3339 instant normalized to UTC ``Z``, or None."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _age_s(observed_at: str | None, now: datetime) -> float | None:
    if observed_at is None:
        return None
    return max(0.0, (now - datetime.fromisoformat(observed_at.replace("Z", "+00:00"))).total_seconds())


def _section(observed_at: object, bound_s: float, now: datetime, *, reason: str | None = None,
             **body: Any) -> dict[str, Any]:
    """A section with its freshness: ``unknown`` with a reason, else ``fresh`` or ``stale`` by age."""
    stamp = _stamp(observed_at)
    if reason is not None or stamp is None:
        return {"state": "unknown", "reason": reason or "no_observation", "observed_at": stamp, **body}
    age = _age_s(stamp, now)
    return {"state": "fresh" if age is not None and age <= bound_s else "stale", "reason": None,
            "observed_at": stamp, "age_s": round(age or 0.0), **body}


def ready_now_state(issues: Mapping[str, Any]) -> dict[str, Any]:
    """The three-state readiness answer: ``ok`` only when every input is complete, never a bare zero.

    ``unknown`` when planning is pending, unknown or stale, workers are unknown, or nothing is ready
    while any gap remains. ``partial`` when some are ready but a gap remains (the count is a floor).
    Gaps are every per-issue state except ready, ready_now, path_conflicts and blocked, plus missing
    repositories and partial planning or worker readings.
    """
    status, workers = issues.get("status"), issues.get("workers")
    coverage = _map(issues.get("coverage"))
    total = _count(coverage.get("ready_now", 0)) or 0
    refs = [ref for row in issues.get("ready_now") or [] if isinstance(row, Mapping) and (ref := _ref(row.get("ref")))]
    gaps = {key: value for key, value in coverage.items()
            if key not in _COVERAGE_TOTALS | _SETTLED_STATES and _count(value) and isinstance(key, str)}
    read, repos = _count(coverage.get("repositories_read")), _count(coverage.get("repositories_total"))
    missing = (repos - read) if read is not None and repos is not None else None
    any_gap = bool(gaps) or missing != 0 or status == "partial" or workers == "partial"
    if status in {"pending", "unknown", "stale", None} or workers in {"unknown", None} or (total == 0 and any_gap):
        state = "unknown"
    elif any_gap:
        state = "partial"
    else:
        state = "ok"
    return {"state": state, "count": total, "public_refs": refs[:10], "public_total": len(refs),
            "gaps": {_GAP_SHORT.get(key, key) if _token(key) else "other": value for key, value in sorted(gaps.items())},
            "repos": [read, repos], "planning_status": _token(status) or "unknown",
            "workers": _token(workers) or "unknown"}


# ---- server side: build the packet from stored readings ----------------------------------------


def _readers() -> Any:
    """The Monitor's reader modules, imported only on the server so the command line stays stdlib-only."""
    from . import (  # noqa: PLC0415 - the CLI must start without FastAPI inside SessionStart's budget
        delegate_router,
        git_hygiene_router,
        journal_router,
        milestones_router,
        model_stats_router,
        ops_router,
        planning,
        state_router,
        subscriptions,
        telemetry_router,
    )

    return SimpleNamespace(delegate=delegate_router, prs=git_hygiene_router, journal=journal_router,
                           milestones=milestones_router, model_stats=model_stats_router, ops=ops_router,
                           planning=planning, state=state_router, subscriptions=subscriptions, telemetry=telemetry_router)


def _free_resets(account: Mapping[str, Any]) -> dict[str, Any]:
    banked = _map(account.get("banked_resets"))
    reading = _map(account.get("reading")).get("status")
    if banked.get("source") != "provider" or banked.get("status") != "ok":
        reason = "no_meter_inventory"
    elif reading != "fresh":
        reason = "stale_meter_reading" if reading == "stale" else "meter_reading_unavailable"
    else:
        return {"count": banked["count"], "expires_at": [item["expires_on"] for item in banked["items"]], "reason": None}
    return {"count": None, "expires_at": [], "reason": reason}


def _planning_section(readers: Any, payload: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    issues = _map(payload.get("issues"))
    status = issues.get("status")
    blockers = []
    private_blockers = 0
    for row in issues.get("blockers") or []:
        if not isinstance(row, Mapping):
            continue
        if row.get("private") is not False or (ref := _ref(row.get("ref"))) is None:
            private_blockers += 1
            continue
        blockers.append({"ref": ref, "total": _count(row.get("total")), "direct": _count(row.get("direct"))})
    reason = None if status in {"ok", "partial", "stale"} else f"planning_{_token(status) or 'unknown'}"
    return _section(issues.get("observed_at"), readers.planning.ISSUE_STALE_S, now, reason=reason,
                    status=_token(status) or "unknown", blockers=blockers[:10], blockers_total=len(blockers),
                    private_blockers=private_blockers, ready_now=ready_now_state(issues))


def _pool_worker_counts(ctx: Any, readers: Any) -> dict[str, int] | None:
    reading = readers.delegate.active_snapshot(ctx).read_stored(wake=False)
    if reading is None:
        return None
    active, age = reading
    if age > readers.prs.LIVE_WORKERS_MAX_AGE_S or not isinstance(active.get("live_by_server"), dict):
        return None
    counts: dict[str, int] = {}
    for task in active["tasks"]:
        agent = readers.state.normalize_seat(task.get("agent"))
        if agent and (pool := readers.state._in_flight_pool_key(agent, task, None)):
            counts[pool] = counts.get(pool, 0) + 1
    return counts


def _pools_section(ctx: Any, readers: Any, payload: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    capacity = {row["pool"]: row for row in payload.get("capacity") or []
                if isinstance(row, Mapping) and _token(row.get("pool"))}
    snapshot = readers.subscriptions.subscriptions_snapshot(now=now)
    config = readers.subscriptions.pace_config_or_none()
    thresholds = (config or {}).get("unspent_headroom")
    workers = _pool_worker_counts(ctx, readers)
    accounts = {row["account"]: row for provider in snapshot["providers"] for row in provider["accounts"]}
    pools = []
    for name, pool in readers.subscriptions.active_pool_ids().items():
        account = accounts.get(name, {})
        row = capacity.get(pool, {})
        headroom = readers.subscriptions.unspent_headroom(account, thresholds, now=now)
        seconds = headroom["resets_in_s"]
        pools.append({"pool": pool, "left_pct": _pct(row.get("remaining_pct")), "reset_at": _stamp(row.get("reset_at")),
                      "burn": _pct(row.get("burn_pct_per_hour")), "sustainable": _pct(row.get("sustainable_pct_per_hour")),
                      "unspent_headroom": headroom, "reset_hours": math.ceil(seconds / 3600) if seconds is not None and seconds > 0 else None,
                      "live_workers": None if workers is None else workers.get(pool, 0),
                      "free_resets": _free_resets(account)})
    pools.sort(key=lambda row: (_HEADROOM_PRIORITY[row["unspent_headroom"]["status"]],
                                row["unspent_headroom"]["resets_in_s"] if row["reset_hours"] is not None else math.inf))
    # The forecast keeps only meter readings within METER_STALE_S, so a reading here is within that bound.
    has_readings = any(row["unspent_headroom"]["status"] != "unknown" or row["left_pct"] is not None
                       or row["free_resets"]["count"] is not None for row in pools)
    return {"state": "fresh" if has_readings else "unknown", "reason": None if has_readings else "no_pool_reading",
            "observed_at": None, "bound_s": int(readers.planning.METER_STALE_S), "pools": pools}


def _planning_and_pools(ctx: Any, now: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    readers = _readers()
    payload = readers.model_stats.stored_planning(ctx, cache_only=True)
    return _planning_section(readers, payload, now), _pools_section(ctx, readers, payload, now)


def _milestones_section(ctx: Any, now: datetime) -> dict[str, Any]:
    milestones_router = _readers().milestones
    payload = milestones_router.stored_milestones(ctx, schedule_refresh=False)
    if payload.get("status") == "pending":
        return _section(None, 0, now, reason="milestones_pending")
    rows, withheld = [], 0
    for repo in payload.get("repositories") or []:
        if not isinstance(repo, Mapping):
            continue
        slug = repo.get("repository")
        for item in repo.get("milestones") or []:
            if not isinstance(item, Mapping):
                continue
            number = _count(item.get("number"))
            ref = _ref(f"{slug}#M{number}") if repo.get("private") is False and number else None
            if ref is None:
                withheld += 1
                continue
            rows.append({"ref": ref, "closed": _count(item.get("closed_issues")), "open": _count(item.get("open_issues")),
                         "pct": _pct(item.get("percent_complete")), "due_on": _stamp(item.get("due_on"))})
    # Due first (soonest), then the least complete.
    rows.sort(key=lambda row: (row["due_on"] is None, row["due_on"] or "", row["pct"] if row["pct"] is not None else 0))
    status = payload.get("status")
    reason = None if status in {"ok", "partial"} else f"milestones_{_token(status) or 'unknown'}"
    return _section(payload.get("observed_at"), milestones_router.FRESHNESS_BOUND_SECONDS, now, reason=reason,
                    status=_token(status) or "unknown", milestones=rows[:10], milestones_total=len(rows),
                    withheld=withheld)


def _workers_section(ctx: Any, now: datetime) -> dict[str, Any]:
    from lu_machinery.dispatcher import placement  # noqa: PLC0415 - server reader only

    readers = _readers()
    bound = readers.prs.LIVE_WORKERS_MAX_AGE_S
    reading = readers.delegate.active_snapshot(ctx).read_stored(wake=True)
    payload, age = reading if reading is not None else ({}, 0.0)
    counts = payload.get("live_by_server")
    if not isinstance(counts, dict) or age > bound:
        counts = None

    # Placement configures limits for peers. Main has no all-worker slot limit.
    limits: dict[str, int | None] = {placement.MAIN: None}
    placement_complete = False
    try:
        peers = placement.PlacementConfiguration.load().servers
    except placement.PlacementError:
        pass
    else:
        limits.update((server, peers[server].worker_limit) for server in sorted(peers) if opaque_host_id(server))
        placement_complete = len(limits) == len(peers) + 1

    unknown = None if counts is None else sum(n for server, n in counts.items() if server not in limits)
    servers = {}
    for server, limit in limits.items():
        live = None if counts is None else counts.get(server, 0)
        # An unattributed worker could be on any server, so assigned counts are only lower bounds.
        free = max(0, limit - live) if limit is not None and live is not None and not unknown else None
        servers[server] = {"live": live if live or not unknown else None, "free": free}
    observed = (now - timedelta(seconds=age)).isoformat() if counts is not None else None
    return _section(observed, bound, now, reason=None if counts is not None else "worker_snapshot_not_live",
                    live=None if counts is None else sum(counts.values()), servers=servers,
                    unknown_attribution=unknown, placement_complete=placement_complete)


def _pull_requests_section(ctx: Any, now: datetime) -> dict[str, Any]:
    prs = _readers().prs
    counts = prs._live_workers(ctx, cache_only=True)
    stored = prs.stored_pull_requests(ctx, schedule_refresh=False)
    if stored is None:
        return _section(None, 0, now, reason="pull_requests_pending")
    payload = prs._with_live_workers(stored[0], counts)
    repos = []
    for row in payload.get("repositories") or []:
        if not isinstance(row, Mapping) or (key := _token(row.get("key"))) is None:
            continue
        public = row.get("private") is False
        entry: dict[str, Any] = {"key": key, "status": _token(row.get("status")) or "unknown",
                                 "open": _count(row.get("open_total")), "live_workers": _count(row.get("live_workers"))}
        failing, queued, blocked, refs = 0, 0, 0, []
        for pr in row.get("pull_requests") or []:
            if not isinstance(pr, Mapping):
                continue
            bad = pr.get("ci") in {"failure", "error"}
            failing += bad
            queued += isinstance(pr.get("queue"), Mapping)
            stuck = pr.get("merge_state") in {"blocked", "dirty", "behind"}
            blocked += stuck
            number = _count(pr.get("number"))
            if public and number and (bad or stuck) and (ref := _ref(f"{row.get('repository')}#{number}")):
                refs.append(ref)
        entry.update(ci_failing=failing, queued=queued, blocked=blocked, refs=refs[:5])
        repos.append(entry)
    reason = None if payload.get("status") == "ok" else f"pull_requests_{_token(payload.get('reason')) or 'unknown'}"
    return _section(payload.get("observed_at"), prs.PULL_REQUESTS_FRESHNESS_BOUND_S, now, reason=reason,
                    repositories=repos, unattributed_workers=_count(payload.get("live_workers_unattributed")))


def _owner_waits_section(ctx: Any, now: datetime) -> dict[str, Any]:
    payload = _readers().journal.stored_owner_waits(ctx)
    if payload is None:
        return _section(None, 0, now, reason="owner_waits_pending")
    if payload.get("availability") != "available":
        return _section(None, 0, now, reason=f"owner_waits_{_token(payload.get('availability')) or 'unknown'}")
    lanes: dict[str, int] = {}
    oldest = None
    for item in payload.get("items") or []:
        if isinstance(item, Mapping) and (lane := _token(item.get("lane"))):
            lanes[lane] = lanes.get(lane, 0) + 1
            since = _stamp(item.get("since"))
            oldest = since if oldest is None or (since is not None and since < oldest) else oldest
    # The CLI's own as_of is when the waits were true, not when this process read them.
    return _section(payload.get("as_of"), OWNER_WAITS_FRESH_S, now, total=_count(payload.get("total")),
                    oldest_since=oldest, lanes=dict(sorted(lanes.items())))


def _alerts_section(ctx: Any, now: datetime) -> dict[str, Any]:
    ops_router = _readers().ops
    payload = ops_router.stored_alerts(ctx)
    if payload is None:
        return _section(None, 0, now, reason="alerts_pending")
    if payload.get("status") != "ok":
        return _section(payload.get("observed_at"), 0, now,
                        reason=f"alerts_{_token(payload.get('reason_code')) or 'unknown'}")
    alerts = []
    for row in payload.get("alerts") or []:
        if isinstance(row, Mapping) and isinstance(name := row.get("alertname"), str) and _ALERT.fullmatch(name):
            subject = row.get("subject")
            alerts.append({"name": name, "severity": _token(row.get("severity")) or "unknown",
                           "subject": _token(subject.lower().replace(" ", "-").replace("+", "-"))
                           if isinstance(subject, str) else None,
                           "starts_at": _stamp(row.get("starts_at"))})
    return _section(payload.get("observed_at"), ops_router.ALERTS_STALE_AFTER_S, now, alerts=alerts[:10],
                    firing=len(alerts), heartbeat=payload.get("heartbeat") is True)


def _telemetry_section(ctx: Any, now: datetime) -> dict[str, Any]:
    telemetry_router = _readers().telemetry
    payload = telemetry_router.stored_public_failures(ctx)
    if payload is None:
        return _section(None, 0, now, reason="telemetry_pending")
    if payload.get("status") != "ok":
        return _section(payload.get("observed_at"), 0, now, reason="telemetry_unavailable")

    def counts(raw: object) -> dict[str, int]:
        rows = [(key, value) for key, value in (raw.items() if isinstance(raw, Mapping) else ())
                if _token(key) and _count(value)]
        return dict(sorted(rows, key=lambda item: (-item[1], item[0]))[:8])

    by_stage = counts(payload.get("failures_by_stage"))
    return _section(payload.get("observed_at"), TELEMETRY_FRESH_S, now, window_hours=telemetry_router.FAILURES_WINDOW_HOURS,
                    failures=sum(by_stage.values()), by_stage=by_stage, top_codes=counts(payload.get("failures_by_code")),
                    log_complete=payload.get("log_complete") is True)


def build_packet(ctx: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """The steering packet from stored readings only. A reader that fails is that section's ``unknown``."""
    now = now or datetime.now(UTC)
    sections: dict[str, dict[str, Any]] = {}

    def run(names: tuple[str, ...], build: Callable[[], Any]) -> None:
        try:
            built = build()
            for name, section in zip(names, built if len(names) > 1 else (built,), strict=True):
                sections[name] = section
        except Exception as exc:  # one broken reader never hides the others
            for name in names:
                sections[name] = {"state": "unknown", "reason": f"{name}_reader_failed:{type(exc).__name__}"[:64],
                                  "observed_at": None}

    run(("planning", "pools"), lambda: _planning_and_pools(ctx, now))
    run(("milestones",), lambda: _milestones_section(ctx, now))
    run(("pull_requests",), lambda: _pull_requests_section(ctx, now))
    run(("workers",), lambda: _workers_section(ctx, now))
    run(("owner_waits",), lambda: _owner_waits_section(ctx, now))
    run(("alerts",), lambda: _alerts_section(ctx, now))
    run(("telemetry",), lambda: _telemetry_section(ctx, now))
    packet = {"schema": SCHEMA, "as_of": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
              "stale": [name for name in SECTIONS if sections[name]["state"] == "stale"],
              "unknown": [name for name in SECTIONS if sections[name]["state"] == "unknown"],
              "sections": {name: sections[name] for name in SECTIONS}, "drill_down": list(DRILL_DOWN)}
    if len(json.dumps(packet, separators=(",", ":")).encode()) > MAX_PACKET_BYTES:
        packet["sections"] = {name: {"state": "unknown", "reason": "packet_over_bound", "observed_at": None}
                              for name in SECTIONS}
        packet["stale"], packet["unknown"] = [], list(SECTIONS)
    return packet


# ---- rendering --------------------------------------------------------------------------------


def fallback_line(reason: str) -> str:
    """The typed one-line answer when no snapshot can be shown (at most 58 bytes)."""
    return f"MONITOR SNAPSHOT: unknown(reason={_token(reason) or 'invalid_reason'})"[:58]


def _state(section: Mapping[str, Any]) -> str:
    state = section.get("state")
    if state not in _STATES:
        return "unknown(invalid)"
    if state == "unknown":
        return f"unknown({_token(section.get('reason')) or 'no_reason'})"
    if (stamp := _stamp(section.get("observed_at"))) is None:
        return f"{state}(within {_n(section.get('bound_s'))}s)"
    return f"{state}@{stamp}"


def _n(value: object) -> str:
    count = _count(value)
    return "?" if count is None else str(count)


def _ready_text(ready: Mapping[str, Any]) -> str:
    gaps = _map(ready.get("gaps"))
    repos = ready.get("repos")
    if not isinstance(repos, list) or len(repos) != 2:
        repos = [None, None]
    gap_text = ", ".join(f"{_token(key) or 'other'}={_n(value)}" for key, value in gaps.items())
    gap_text = (gap_text + ", " if gap_text else "") + f"repos={_n(repos[0])}/{_n(repos[1])}"
    state, count, public = ready.get("state"), _n(ready.get("count")), _n(ready.get("public_total"))
    if state == "ok":
        return f"ready_now={count}" + ("" if public == count else f" (public_refs={public})")
    if state == "partial":
        return f"ready_now=partial(>={count}, public_refs={public}, {gap_text})"
    planning = _token(ready.get("planning_status")) or "unknown"
    workers = _token(ready.get("workers")) or "unknown"
    return f"ready_now=unknown(planning={planning}, workers={workers}, {gap_text})"


def _free_resets_text(row: Mapping[str, Any]) -> str:
    resets = _map(row.get("free_resets"))
    count = _count(resets.get("count"))
    if count is None:
        reason = _token(resets.get("reason"))
        return f"unknown({reason if reason in _FREE_RESET_REASONS else 'meter_reading_unavailable'})"
    raw = resets.get("expires_at")
    expiries = [stamp for value in raw[:10] if isinstance(value, str) and _STAMP.fullmatch(value)
                and (stamp := _stamp(value))] if isinstance(raw, list) else []
    if len(expiries) < count:
        expiries.append("expiry_unknown")
    return f"{count}({','.join(expiries)})" if expiries else str(count)


def _pool_text(row: Mapping[str, Any], *, detail: int, include_free_resets: bool) -> str:
    warning = _map(row.get("unspent_headroom"))
    status = _token(warning.get("status"))
    left = _pct(row.get("left_pct"))
    if status in _HEADROOM_PRIORITY:
        projected = _count(warning.get("projected_left_pct"))
        projected_text = str(projected) if projected is not None and projected <= 100 else "?"
        hours, workers = _n(row.get("reset_hours")), _n(row.get("live_workers"))
        if detail:
            text = f"{row['pool']}={status}({projected_text}% projected, {hours}h to reset, workers={workers})"
        else:
            text = f"{row['pool']}={status}({projected_text}%/{hours}h/{workers})"
        if detail and left is not None:
            text += f" left={left}%"
    else:
        text = f"{row['pool']}={left if left is not None else '?'}%"
    if detail:
        if _stamp(row.get("reset_at")):
            text += f" reset={row['reset_at'][:16]}Z"
        if (burn := _pct(row.get("burn"))) is not None:
            text += f" burn={burn}/h"
    if include_free_resets:
        text += f" free_resets={_free_resets_text(row)}"
    return text


def _lines(packet: Mapping[str, Any], *, detail: int, profile: str, include_free_resets: bool = True) -> list[str]:
    """Text lines at a detail level: 2 full, 1 short lists, 0 the compact digest (top entry of each list)."""
    sections = _map(packet.get("sections"))

    def get(name: str) -> Mapping[str, Any]:
        value = sections.get(name)
        return value if isinstance(value, Mapping) else {"state": "unknown", "reason": "missing"}

    # The digest still names the top entry of each list: the first screen always shows the top blocker.
    keep = {2: 10 if profile == "cto" else 5, 1: 3, 0: 1}[detail]
    stale = [name for name in packet.get("stale") or [] if _token(name)]
    unknown = [name for name in packet.get("unknown") or [] if _token(name)]
    lines = [f"MONITOR SNAPSHOT as_of={_stamp(packet.get('as_of')) or '?'} seat={profile} ({POINTER})",
             f"stale=[{','.join(stale)}] unknown=[{','.join(unknown)}]"]

    pools = get("pools")
    pool_rows = [row for row in pools.get("pools") or [] if isinstance(row, Mapping) and _token(row.get("pool"))]
    if not include_free_resets:
        pool_rows = [row for row in pool_rows if _pct(row.get("left_pct")) is not None or row.get("unspent_headroom")]
        if not pool_rows:
            pools = {"state": "unknown", "reason": "no_pool_reading"}
    pool_text = "; ".join(_pool_text(row, detail=detail, include_free_resets=include_free_resets) for row in pool_rows)
    fields = " (% projected / reset / live workers)" if not detail and any(
        row.get("unspent_headroom") for row in pool_rows
    ) else ""
    lines.append(f"pools [{_state(pools)}]{fields}: {pool_text or 'none read'}")

    planning = get("planning")
    blockers = [row for row in planning.get("blockers") or [] if isinstance(row, Mapping) and _ref(row.get("ref"))]
    text = "; ".join(f"{row['ref']} blocks {_n(row.get('total'))}" for row in blockers[:keep])
    lines.append(f"planning [{_state(planning)}]: blockers={_n(planning.get('blockers_total'))}"
                 f"(+{_n(planning.get('private_blockers'))} private){': ' + text if text else ''}")
    ready = _map(planning.get("ready_now"))
    refs = [ref for ref in ready.get("public_refs") or [] if _ref(ref)]
    lines.append("  " + _ready_text(ready) + (f": {' '.join(refs[:keep])}" if refs and keep else ""))

    milestones = get("milestones")
    rows = [row for row in milestones.get("milestones") or [] if isinstance(row, Mapping) and _ref(row.get("ref"))]
    text = "; ".join(f"{row['ref']} {_n(row.get('closed'))}/{_n((row.get('closed') or 0) + (row.get('open') or 0))}"
                     + (f" due {row['due_on'][:10]}" if _stamp(row.get("due_on")) else "") for row in rows[:keep])
    lines.append(f"milestones [{_state(milestones)}]: {_n(milestones.get('milestones_total'))} open"
                 f" (+{_n(milestones.get('withheld'))} withheld){': ' + text if text else ''}")

    prs = get("pull_requests")
    repos = [row for row in prs.get("repositories") or [] if isinstance(row, Mapping) and _token(row.get("key"))]
    parts = []
    for row in repos:
        refs = [ref for ref in row.get("refs") or [] if _ref(ref)]
        part = f"{row['key']} open={_n(row.get('open'))} fail={_n(row.get('ci_failing'))} queued={_n(row.get('queued'))}"
        if detail:
            part += f" blocked={_n(row.get('blocked'))}" + (f" {' '.join(refs[:keep])}" if refs and keep else "")
        parts.append(part)
    lines.append(f"pull_requests [{_state(prs)}]: " + ("; ".join(parts) if parts else "none read"))

    workers, waits, alerts = get("workers"), get("owner_waits"), get("alerts")
    worker_parts = [f"live={_n(workers.get('live'))}"]
    unattributed = _count(workers.get("unknown_attribution"))
    for server, values in _map(workers.get("servers")).items():
        if not isinstance(server, str) or not opaque_host_id(server):
            continue
        row = _map(values)
        live, free = _count(row.get("live")), _count(row.get("free"))
        live_text = "=unknown" if live is None else f"{'>=' if unattributed else '='}{live}"
        worker_parts.append(f"{server} live{live_text} free={free if free is not None else 'unknown'}")
    if unattributed:
        worker_parts.append(f"unknown_attribution={unattributed}")
    if workers.get("placement_complete") is False:
        worker_parts.append("placement=unknown")
    lines.append(f"workers [{_state(workers)}]: " + "; ".join(worker_parts))
    lanes = _map(waits.get("lanes"))
    lane_text = ", ".join(f"{lane} {_n(count)}" for lane, count in lanes.items() if _token(lane)) if detail else ""
    lines.append(f"owner_waits [{_state(waits)}]: open={_n(waits.get('total'))}"
                 + (f" oldest={_stamp(waits.get('oldest_since'))}" if _stamp(waits.get("oldest_since")) else "")
                 + (f" ({lane_text})" if lane_text else ""))
    firing = [row for row in alerts.get("alerts") or [] if isinstance(row, Mapping)
              and isinstance(row.get("name"), str) and _ALERT.fullmatch(row["name"])]
    text = "; ".join(f"{row['name']}[{_token(row.get('severity')) or '?'}]"
                     + (f" {row['subject']}" if _token(row.get("subject")) else "") for row in firing[:keep])
    lines.append(f"alerts [{_state(alerts)}]: firing={_n(alerts.get('firing'))}"
                 f" heartbeat={'ok' if alerts.get('heartbeat') is True else 'missing'}{': ' + text if text else ''}")

    telemetry = get("telemetry")
    stages = _map(telemetry.get("by_stage"))
    text = ", ".join(f"{stage} {_n(count)}" for stage, count in list(stages.items())[:keep] if _token(stage))
    lines.append(f"telemetry {_n(telemetry.get('window_hours'))}h [{_state(telemetry)}]:"
                 f" failures={_n(telemetry.get('failures'))}{' (' + text + ')' if text else ''}")
    if detail == 2:
        lines.append("drill-down: " + " ".join(DRILL_DOWN))
    return lines


def render_steering_text(packet: Mapping[str, Any], *, profile: str, max_bytes: int) -> str:
    """Seat text within ``max_bytes`` UTF-8 bytes: full, then shorter lists, then the digest, then the fallback.

    Every value is re-checked against the allowlisted shapes, so a packet from anywhere renders only
    refs, enum tokens, counts and timestamps.
    """
    if profile not in SEAT_BYTES:
        return fallback_line("invalid_seat")
    if not isinstance(packet, Mapping) or packet.get("schema") != SCHEMA:
        return fallback_line("invalid_packet")
    # Keep the capacity digest within reach when the reset inventory would force a fallback.
    for detail, include_free_resets in ((2, True), (1, True), (0, True), (0, False)):
        text = "\n".join(_lines(packet, detail=detail, profile=profile, include_free_resets=include_free_resets))
        if len(text.encode()) <= max_bytes:
            return text
    return fallback_line("over_budget")


# ---- command line -----------------------------------------------------------------------------


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _loopback_target(base: str) -> tuple[str, int]:
    """The numeric loopback address and port of the Monitor URL; anything else is refused, never read."""
    try:
        parts = urlsplit(base.strip())
        port = parts.port or 80
    except ValueError as exc:
        raise _Refused("invalid_monitor_url") from exc
    if parts.scheme != "http" or parts.username or parts.password or parts.path not in {"", "/"} or parts.query:
        raise _Refused("non_loopback_monitor_url")
    # Numeric only: no name lookup, so no resolver or hosts entry can redirect the read.
    host = {"localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "::1"}.get(parts.hostname or "")
    if host is None:
        raise _Refused("non_loopback_monitor_url")
    return host, port


def fetch_packet(base: str, *, timeout: float) -> dict[str, Any]:
    """GET the steering view directly from the loopback Monitor: no proxy, no redirect, at most 16 KiB."""
    host, port = _loopback_target(base)
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", ROUTE, headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise _Refused(f"http_{response.status}")
        body = response.read(MAX_PACKET_BYTES + 1)
    except TimeoutError as exc:
        raise _Refused("timeout") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise _Refused("monitor_unreachable") from exc
    finally:
        connection.close()
    if len(body) > MAX_PACKET_BYTES:
        raise _Refused("oversize")
    try:
        packet = json_depth.loads(body, max_depth=16)
    except (ValueError, RecursionError) as exc:
        raise _Refused("invalid_response") from exc
    if not isinstance(packet, dict):
        raise _Refused("invalid_response")
    return packet


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -I -m lu_machinery.api.orient_steering",
        description="Print the Monitor steering snapshot for a seat. Reads only the loopback Monitor's stored "
                    "readings; any failure prints one 'MONITOR SNAPSHOT: unknown(reason=...)' line.",
    )
    parser.add_argument("--seat", choices=sorted(SEAT_BYTES), required=True, help="layout and size budget")
    parser.add_argument("--max-bytes", type=int, default=None, help="UTF-8 byte cap (default: the seat's budget)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="HTTP timeout in seconds")
    args = parser.parse_args(argv)
    budget = SEAT_BYTES[args.seat] if args.max_bytes is None else min(args.max_bytes, SEAT_BYTES[args.seat])
    try:
        if budget < FALLBACK_RESERVE_BYTES:
            raise _Refused("budget_exhausted")
        packet = fetch_packet(os.environ.get("LU_MONITOR_LOOPBACK") or DEFAULT_MONITOR, timeout=args.timeout)
        text = render_steering_text(packet, profile=args.seat, max_bytes=budget)
    except _Refused as refused:
        text = fallback_line(refused.reason)
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
