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
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from functools import cache
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlsplit

from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.common import json_depth

SCHEMA = "orient-steering.v1"
BRIEF_SCHEMA = "monitor-brief.v1"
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
_GITHUB_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]{1,39}/[A-Za-z0-9_.-]{1,100}/(?:issues|pull)/[1-9][0-9]{0,9}", re.ASCII)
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
_PROMPTS_FRESH_S = 600.0  # not-a-parameter: matches prompts.html 10-minute age display bound
_HOME_BRIEF_ITEMS_LIMIT = 25  # not-a-parameter: agreed Home brief result bound (#3973)
_COMMIT_PREFIX_RE = re.compile(
    r"^(?:feat|fix|chore|docs|refactor|perf|test|build|ci|style|revert)(?:\([^)]+\))?!?:\s*",
    re.IGNORECASE,
)
_UNREAD_OWNER_STEP_STATES = frozenset({
    "missing",
    "outdated",
    "next",
    "does not count",
    "done under an older plan",
    "unknown",
})
_UNOWNED_AREA_STATES = frozenset({"unowned", "ended_without_successor", "missing"})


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
        account_logins,
        ai_accounts,
        config,
        delegate_router,
        fleet_workers_router,
        git_hygiene_router,
        journal_router,
        milestones_router,
        model_stats_router,
        occupancy_sanitize,
        ops_router,
        opsec_sanitize,
        owner_orders_router,
        page_life,
        page_life_router,
        page_live,
        planning,
        prompts_router,
        session_streams_router,
        snapshot_store,
        state_helpers,
        state_router,
        subscription_usage,
        subscriptions,
        telemetry_router,
    )

    return SimpleNamespace(account_logins=account_logins, ai_accounts=ai_accounts,
                           sanitize=occupancy_sanitize, config=config, delegate=delegate_router, prs=git_hygiene_router,
                           journal=journal_router, milestones=milestones_router, model_stats=model_stats_router,
                           ops=ops_router, opsec=opsec_sanitize, owner_orders=owner_orders_router,
                           page_life=page_life, page_life_router=page_life_router, page_live=page_live, planning=planning,
                           prompts=prompts_router, session_streams=session_streams_router,
                           snapshot_store=snapshot_store, state_helpers=state_helpers, state=state_router,
                           sub_usage=subscription_usage, subscriptions=subscriptions, telemetry=telemetry_router,
                           workers=fleet_workers_router)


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
    states = readers.subscriptions.pool_statuses(snapshot, config=config, now=now, readings=readers.subscriptions.READINGS)
    workers = _pool_worker_counts(ctx, readers)
    accounts = {row["account"]: row for provider in snapshot["providers"] for row in provider["accounts"]}
    pools = []
    for name, pool in readers.subscriptions.shown_pool_ids().items():
        account = accounts.get(name, {})
        row = capacity.get(pool, {})
        headroom = states[pool]["unspent_headroom"]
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

    # No server has a worker limit: placement admits on measured memory (#2960), so only live counts are shown.
    known = [placement.MAIN]
    placement_complete = False
    try:
        peers = placement.PlacementConfiguration.load().servers
    except placement.PlacementError:
        pass
    else:
        known += [server for server in sorted(peers) if opaque_host_id(server)]
        placement_complete = len(known) == len(peers) + 1

    unknown = None if counts is None else sum(n for server, n in counts.items() if server not in known)
    servers = {}
    for server in known:
        live = None if counts is None else counts.get(server, 0)
        # An unattributed worker could be on any server, so assigned counts are only lower bounds.
        servers[server] = {"live": live if live or not unknown else None}
    observed = (now - timedelta(seconds=age)).isoformat() if counts is not None else None
    return _section(observed, bound, now, reason=None if counts is not None else "worker_snapshot_not_live",
                    live=None if counts is None else sum(counts.values()), servers=servers,
                    unknown_attribution=unknown, placement_complete=placement_complete)


def _held(pr: Mapping[str, Any]) -> bool:
    # Older snapshots only have the public title. New readings carry the flag even when the title is withheld.
    title = pr.get("title")
    return pr.get("held") is True or (isinstance(title, str) and title.lower().startswith("[hold]"))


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
        failing, queued, blocked, drafts, held, refs = 0, 0, 0, 0, 0, []
        for pr in row.get("pull_requests") or []:
            if not isinstance(pr, Mapping):
                continue
            bad = pr.get("ci") in {"failure", "error"}
            failing += bad
            queued += isinstance(pr.get("queue"), Mapping)
            draft, on_hold = pr.get("draft") is True, _held(pr)
            drafts += draft
            held += on_hold
            if draft or on_hold:
                continue
            stuck = pr.get("merge_state") in {"blocked", "dirty", "behind"}
            blocked += stuck
            number = _count(pr.get("number"))
            if public and number and (bad or stuck) and (ref := _ref(f"{row.get('repository')}#{number}")):
                refs.append(ref)
        entry.update(ci_failing=failing, queued=queued, blocked=blocked, drafts=drafts, held=held,
                     missing=_count(row.get("missing")), coverage_note=row.get("coverage_note"), refs=refs[:5])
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


# ---- daily brief projection: GET /api/monitor/brief/v1 ----------------------------------------

_BRIEF_TELEMETRY_TTL_S = 60.0
_FUTURE_SKEW_S = 5.0
_AUTO_DEP_RE = re.compile(r"^(?:build|chore)\(deps(?:-dev)?\)\s*:|^deps\s*:|\bdependabot\b", re.IGNORECASE)


def _clean_text(value: object, readers: Any, *, max_len: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch for ch in " ".join(readers.opsec.sanitize_text(value).split()) if ch.isprintable()).strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_len:
        return cleaned
    window = cleaned[:max_len]
    min_sentence = max(20, int(max_len * 0.45))
    for match in reversed(list(re.finditer(r"[.!?](?:\s|$)", window))):
        end = match.start() + 1
        if end >= min_sentence:
            return window[:end].strip()
    cut = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut or cleaned[: max_len - 1]}…"


def _safe_url(value: object) -> str | None:
    return value if isinstance(value, str) and _GITHUB_URL.fullmatch(value) else None


def _github_url_slug(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or (parsed.hostname or "").lower() != "github.com":
        return None
    parts = [part for part in parsed.path.split("/") if part]
    return f"{parts[0]}/{parts[1]}".lower() if len(parts) >= 2 else None


def _safe_page_url(value: object, content_site: str | None) -> str | None:
    if not isinstance(value, str) or any(ch.isspace() or not ch.isprintable() for ch in value):
        return None
    if _safe_url(value) or (content_site and value.startswith(f"{content_site}/")):
        return value
    return None


def _repo_label(key: str, raw_name: object, private: bool, monitor: Any, readers: Any) -> str:
    if private:
        return "Private infrastructure" if key == "infra-private" else "Private repository"
    named = monitor.named.get(key) or next((p for p in monitor.named.values() if p.key == key), None)
    return named.name if named else (_clean_text(raw_name, readers, max_len=64) or key)


def _brief_src(
    source: str, observed_at: object, bound_s: float | None, now: datetime, *,
    reason: str | None = None, state: str | None = None, age_s: float | None = None,
) -> dict[str, Any]:
    """One source of the brief: judged by its own limit now, and by ``bound_s`` for as long as the brief is shown.

    The stored brief is served for a minute and then stays on the page, so ``bound_s`` is never shorter than the
    brief's own limit. A source limit of a minute would mark every section stale just before each new brief.
    """
    from .snapshot_store import SNAPSHOT_SPECS_BY_KEY  # noqa: PLC0415 - server reader only

    stamp, limit = _stamp(observed_at), (int(bound_s) if bound_s and bound_s > 0 else None)
    bound = None if limit is None else max(limit, int(SNAPSHOT_SPECS_BY_KEY["monitor:brief:v1"].stale_after_s))
    if reason is not None and state is None:
        return {"source": source, "observed_at": stamp, "age_s": None, "bound_s": bound, "state": "unknown", "reason": reason}
    if age_s is not None and age_s >= 0:
        stamp = stamp or _stamp((now - timedelta(seconds=age_s)).isoformat())
        measured = round(age_s, 1)
    elif stamp is not None:
        raw_age = (now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds()
        if raw_age < -_FUTURE_SKEW_S:
            return {"source": source, "observed_at": stamp, "age_s": None, "bound_s": bound, "state": "unknown", "reason": "invalid_clock"}
        measured = round(max(0.0, raw_age), 1)
    else:
        return {"source": source, "observed_at": None, "age_s": None, "bound_s": bound, "state": "unknown", "reason": reason or "no_observation"}
    expired = limit is not None and measured > limit
    return {"source": source, "observed_at": stamp, "age_s": measured, "bound_s": bound,
            "state": "stale" if expired else (state or "fresh"), "reason": f"{source}_stale" if expired and not reason else reason}


def _combine_brief(sources: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    timed = [s for s in sources.values() if isinstance(s.get("age_s"), (int, float)) and isinstance(s.get("bound_s"), int)]
    lead = min(timed, key=lambda s: s["bound_s"] - s["age_s"]) if timed else next((s for s in sources.values() if s.get("observed_at")), None)
    states = [s["state"] for s in sources.values()]
    if all(st == "unknown" for st in states):
        state, reason = "unknown", next((s["reason"] for s in sources.values() if s.get("reason")), "unavailable")
    elif any(st == "stale" for st in states):
        state, reason = "stale", next((s["reason"] or f"{k}_stale" for k, s in sources.items() if s["state"] == "stale"), "stale")
    elif any(st in {"unknown", "partial"} for st in states):
        state, reason = "partial", next((s["reason"] or f"{k}_{s['state']}" for k, s in sources.items() if s["state"] in {"unknown", "partial"}), "partial")
    else:
        state, reason = "fresh", None
    return {"source": ",".join(sources), "observed_at": lead["observed_at"] if lead else None,
            "age_s": lead["age_s"] if lead else None, "bound_s": lead["bound_s"] if lead else None, "state": state, "reason": reason}


def _confirmed_title(item: Mapping[str, Any], confirmed: frozenset[tuple[str, str]], readers: Any) -> dict[str, Any]:
    """The row as the page gets it. Checked again: an old snapshot may outlive GitHub's last confirmation."""
    confirmed_keys = {key for key, _slug in confirmed}
    is_private = item.get("private") is True
    repo = item["repository"]
    repo_public = repo in confirmed_keys
    public = not is_private and repo_public
    withheld = item["title_withheld"] or (item["title"] is not None and not public)
    # The store checks a shown repository once more when it serves an older brief. Without a key the label is a general one.
    if "results" in item:
        raw_res = item.get("results")
        safe_res = (
            [r for r in raw_res if isinstance(r, Mapping) and (_safe_url(r.get("url")) or (isinstance(u := r.get("url"), str) and u.startswith("/") and not u.startswith("//")))]
            if public and isinstance(raw_res, list) else []
        )
    else:
        safe_res = None
    return {
        **item,
        "repository": repo if repo_public else None,
        "project": item["project"] if (repo_public or repo is None) else None,
        "title": None if withheld else _clean_text(item["title"], readers),
        "title_withheld": withheld,
        **({"progress": None} if not public and "progress" in item else {}),
        **({"results": safe_res} if safe_res is not None else {}),
    }


def _brief_running(ctx: Any, readers: Any, confirmed: frozenset[tuple[str, str]], now: datetime) -> dict[str, Any]:
    """Who works on what: running, starting and queued tasks, helpers below their starter."""
    bound = int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S)
    empty: dict[str, Any] = {"total": None, "waiting": None, "items": []}
    stored = readers.workers.stored_work(ctx, readers.workers.RUNNING_WORK)
    if stored is None:
        return {**_brief_src("task_store", None, bound, now, reason="task_store_not_read_yet"), **empty}
    work, age = stored
    if not work["readable"]:
        return {**_brief_src("task_store", None, bound, now, reason="task_store_unreadable"), **empty}
    reason = ("some_task_records_unreadable" if not work["complete"] else "waiting_starts_unreadable" if not work["queue_readable"] else None)
    public_areas, area_labels = _area_catalog()
    task_areas = _active_task_areas(ctx, readers, public_areas, area_labels)
    stack: list[tuple[int, str | None]] = []
    items = []
    for item in work["items"]:
        depth = item.get("depth") if isinstance(item.get("depth"), int) else 0
        while stack and stack[-1][0] >= depth:
            stack.pop()
        ancestor_area = next((a for _, a in reversed(stack) if a), None)
        own_area: str | None = None
        if not item.get("private") and isinstance(t := item.get("title"), str) and t in public_areas:
            own_area = t
        elif isinstance(tid := item.get("task_id"), str) and tid in task_areas:
            own_area = task_areas[tid]
        elif isinstance(raw_a := item.get("area"), str) and raw_a in public_areas:
            own_area = raw_a
        resolved_area = own_area or ancestor_area
        stack.append((depth, resolved_area))
        started = _stamp(item["started_at"])
        since = (now - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds() if started else None
        confirmed_row = _confirmed_title(item, confirmed, readers)
        items.append({**confirmed_row, "area": resolved_area if resolved_area in public_areas else None,
                      "age_s": round(since) if since is not None and since >= 0 else None})
    meta = _brief_src("task_store", None, bound, now, age_s=age, state="partial" if reason else None, reason=reason)
    return {**meta, "total": work["total"], "waiting": work["waiting"] if work["queue_readable"] else None, "items": items}


def _brief_ended(ctx: Any, readers: Any, confirmed: frozenset[tuple[str, str]], now: datetime, request: Any) -> dict[str, Any]:
    """Keep all failures and enough other rows for Fleet's latest 20, in the collector's order."""
    bound = int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S)
    stored = readers.workers.stored_work(ctx, readers.workers.ENDED_WORK)
    if stored is None or not stored[0]["readable"]:
        reason = "task_store_not_read_yet" if stored is None else "task_store_unreadable"
        return {**_brief_src("task_store", None, bound, now, reason=reason), **_NOTHING_ENDED}
    work = stored[0]
    state, gap = (None, None) if work["complete"] else ("partial", "some_task_records_unreadable")
    meta = _brief_src("task_store", work["read_at"], bound, now, state=state, reason=gap)
    reasons: dict[str, Counter[str]] = {result: Counter() for result in ("deferred", "not_started")}
    items = []
    stopped = completed = 0
    # Only the in-process snapshot collector supplies this list. It never goes into the HTTP response.
    seat_rows = request.scope.get("seat_ended") if request is not None else None
    for item in work["items"]:
        result = item["result"]
        if result in ("finished", "stopped"):
            completed += 1
            stopped += result == "stopped"
        visible = result == "failed" or (result in ("finished", "stopped") and completed <= 20)
        if result in reasons:
            reasons[result][item["code"] or "other"] += 1
        if not visible and seat_rows is None:
            continue
        row = _confirmed_title(item, confirmed, readers)
        if visible:
            items.append(row)
        if seat_rows is not None:
            seat_row = {k: row.get(k) for k in ("task_id", "result", "code", "agent", "model", "repository", "title", "ended_at")}
            if row.get("private") is True:
                seat_row["title"] = None
                if row.get("repository") not in {key for key, _slug in confirmed}:
                    seat_row["repository"] = None
            seat_rows.append(seat_row)
    return {**meta, "window_hours": work["window_hours"], "other_servers": work["other_servers"],
            "total": work["total"], "stopped": stopped, "failed": work["failed"],
            "deferred": sum(reasons["deferred"].values()), "not_started": sum(reasons["not_started"].values()),
            "start_reasons": reasons, "items": items}


_NOTHING_ENDED: dict[str, Any] = {"window_hours": None, "other_servers": [], "total": None, "failed": None, "items": []}


def _brief_cloud(ctx: Any, readers: Any, confirmed: frozenset[tuple[str, str]], now: datetime) -> dict[str, Any]:
    """The agents that work on machines of the provider, by the last sign of each."""
    bound = int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S)
    stored = readers.workers.stored_work(ctx, readers.workers.CLOUD_WORK)
    if stored is None or not stored[0]["readable"]:
        reason = "cloud_agents_not_read_yet" if stored is None else "cloud_agents_unreadable"
        return {**_brief_src("cloud_agents", None, bound, now, reason=reason), "branches_age_s": None, "items": []}
    work, age = stored
    gap = {"state": "partial", "reason": "some_cloud_agents_unreadable"} if work["unreadable"] else {}
    oldest = work["branches_age_s"]
    return {**_brief_src("cloud_agents", None, bound, now, age_s=age, **gap),
            "branches_age_s": round(oldest + age) if oldest is not None else None,
            "items": [_confirmed_title(item, confirmed, readers) for item in work["items"]]}


@cache
def _area_catalog() -> tuple[frozenset[str], dict[str, str]]:
    """Public area allowlist and stream/lane/alias -> public area name map (never external_areas)."""
    from lu_machinery.config_layer import ConfigLayerError, load_config_data  # noqa: PLC0415 - server reader only

    names: set[str] = {"CTO"}
    epic_labels: dict[int, str] = {}
    labels: dict[str, str] = {}
    try:
        rep = load_config_data("coordinator_reporting.yaml")
    except (ConfigLayerError, OSError, ValueError):
        rep = {}
    for stream in (rep.get("streams") if isinstance(rep, Mapping) else None) or []:
        if isinstance(stream, Mapping) and isinstance(nm := (stream.get("area_name") or stream.get("name")), str) and nm.strip():
            clean = nm.strip()
            names.add(clean)
            if isinstance(ep := stream.get("epic"), int):
                epic_labels[ep] = clean
                labels[f"epic:{ep}"] = clean
    for area in (rep.get("areas") if isinstance(rep, Mapping) else None) or []:
        if isinstance(area, Mapping) and isinstance(nm := area.get("name"), str) and nm.strip():
            clean = nm.strip()
            names.add(clean)
            if isinstance(aid := area.get("id"), str) and aid.strip():
                k = aid.strip().lower()
                labels[k] = labels[f"area:{k}"] = clean
    try:
        tax = load_config_data("fleet_taxonomy.yaml")
    except (ConfigLayerError, OSError, ValueError):
        tax = {}
    for area_key, area_cfg in ((tax.get("areas") if isinstance(tax, Mapping) else None) or {}).items():
        if not isinstance(area_key, str) or not isinstance(area_cfg, Mapping):
            continue
        matched = next((epic_labels[e["number"]] for e in area_cfg.get("epics") or [] if isinstance(e, Mapping) and isinstance(e.get("number"), int) and e["number"] in epic_labels), None)
        if matched is not None:
            for k in (area_key, *(a for a in (area_cfg.get("aliases") or []) if isinstance(a, str))):
                labels.setdefault(k.strip().lower(), matched)
    return frozenset(names), labels


def _public_area_names() -> frozenset[str]:
    return _area_catalog()[0]


def _active_task_areas(ctx: Any, readers: Any, public_areas: frozenset[str], area_labels: Mapping[str, str]) -> dict[str, str]:
    """Map active task_ids to public area names solely from their lead's stream/orchestrator metadata (never titles)."""
    reading = readers.delegate.active_snapshot(ctx).read_stored(wake=False)
    raw_tasks = reading[0].get("tasks") if reading is not None and isinstance(reading[0], Mapping) else None
    if not isinstance(raw_tasks, list):
        return {}
    by_id: dict[str, Mapping[str, Any]] = {tid: t for t in raw_tasks if isinstance(t, Mapping) and isinstance(tid := t.get("task_id"), str) and tid}
    resolved: dict[str, str] = {}
    for tid, row in by_id.items():
        cur: Mapping[str, Any] | None = row
        seen: set[str] = set()
        for _ in range(8):  # not-a-parameter: parent-chain cycle guard (#3973)
            if cur is None:
                break
            cand = next((area_labels[k] for f in ("parent_stream", "orchestrator") if isinstance(v := cur.get(f), str) and (k := v.strip().lower()) in area_labels), None)
            if cand in public_areas:
                resolved[tid] = cand
                break
            pid = cur.get("parent_task_id")
            if not isinstance(pid, str) or not pid or pid in seen:
                break
            seen.add(pid)
            cur = by_id.get(pid)
    return resolved


def _lane_display_name(lane: object) -> str | None:
    if not isinstance(lane, str) or not lane.strip():
        return None
    raw = lane.strip()
    return raw if raw == "Withheld" else _area_catalog()[1].get(raw.lower(), raw)


def _brief_needs_answer(ctx: Any, readers: Any, monitor: Any, confirmed: frozenset[tuple[str, str]], now: datetime) -> dict[str, Any]:
    payload, bound = readers.journal.stored_owner_waits(ctx), int(OWNER_WAITS_FRESH_S)
    if payload is None or payload.get("availability") != "available":
        reason = "owner_waits_pending" if payload is None else f"owner_waits_{_token(payload.get('availability')) or 'unknown'}"
        return {**_brief_src("owner_waits", None, bound, now, reason=reason), "total": None, "items": [], "owner_waits": payload}
    projected = readers.journal._monitor_owner_waits(payload, monitor, confirmed)
    meta = _brief_src("owner_waits", projected.get("as_of"), bound, now)
    raw_items = projected.get("items") or []
    items = [
        {**item, "lane_label": _lane_display_name(item.get("lane"))}
        if isinstance(item, Mapping) else item
        for item in raw_items
    ]
    known = meta["state"] != "unknown"
    return {**meta, "total": len(items) if known else None, "items": items if known else [], "owner_waits": projected}


def _brief_owner_orders(
    ctx: Any, readers: Any, monitor: Any, confirmed: frozenset[tuple[str, str]], now: datetime,
) -> dict[str, Any]:
    payload, bound = readers.owner_orders.stored_owner_orders(ctx), int(OWNER_WAITS_FRESH_S)
    if payload is None or payload.get("availability") != "available":
        reason = (
            "owner_orders_pending"
            if payload is None
            else f"owner_orders_{_token(payload.get('availability')) or 'unknown'}"
        )
        return {
            **_brief_src("owner_orders", None, bound, now, reason=reason),
            "total_unproven": None,
            "groups_total": None,
            "overflow": None,
            "counts": None,
            "items": [],
        }
    projected = readers.owner_orders._monitor_owner_orders(payload, monitor, confirmed)
    meta = _brief_src("owner_orders", projected.get("as_of"), bound, now)
    known = meta["state"] != "unknown"
    items = (projected.get("items") or [])[:10] if known else []
    return {
        **meta,
        "total_unproven": projected.get("total_unproven") if known else None,
        "groups_total": projected.get("groups_total") if known else None,
        "overflow": projected.get("overflow") if known else None,
        "counts": projected.get("counts") if known else None,
        "items": items,
    }


def _brief_coordinators(ctx: Any, readers: Any, now: datetime, request: Any, wait_whats: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    from starlette.requests import Request  # noqa: PLC0415 - server reader only

    from lu_machinery.common import json_depth  # noqa: PLC0415 - server reader only

    req = request or Request({"type": "http", "method": "GET", "path": "/api/monitor/brief/v1", "scheme": "http",
                              "headers": [(b"host", b"127.0.0.1:8765")], "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765)})
    resp = readers.session_streams.coordinator_status(req, ctx)
    data, bound = json_depth.loads(bytes(resp.body), max_depth=64), int(readers.session_streams._COORDINATOR_STALE_AFTER_S)
    raw_age = resp.headers.get("x-snapshot-age-s")
    age = float(raw_age) if raw_age and raw_age.replace(".", "", 1).isdigit() else None
    if data.get("registry_available") is not True or data.get("reporting_policy_available") is not True or resp.headers.get("x-snapshot-state") == "unavailable":
        reason = "coordinator_roster_unavailable" if data.get("registry_available") is not True else (
            "reporting_policy_unavailable" if data.get("reporting_policy_available") is not True else "coordinators_unavailable")
        return _brief_src("coordinators", None, bound, now, reason=reason), [], True
    meta, items = _brief_src("coordinators", None, bound, now, age_s=age), []
    planned_starts: list[dict[str, str]] = []
    areas_without_lead: list[dict[str, Any]] = []
    stalled_areas: list[dict[str, Any]] = []
    project_reasons: dict[str, str] = {}
    counts = {"working": 0, "waiting": 0, "attention": 0, "unowned": 0, "resting": 0, "unknown": 0, "total": 0}
    for row in data.get("coordinators") or []:
        # External registrations have no local turn to monitor in the brief.
        if not isinstance(row, Mapping) or row.get("owner_state") == "external":
            continue
        counts["total"] += 1
        os_val = row.get("owner_state")
        name, blocker = _clean_text(row.get("name"), readers, max_len=64) or "Coordinator", _clean_text(row.get("blocker"), readers, max_len=90)
        need_text = _clean_text(row.get("need"), readers, max_len=120)  # not-a-parameter: UI text clamp (#3973)
        next_text = _clean_text(row.get("next"), readers, max_len=120)  # not-a-parameter: UI text clamp (#3973)
        recorded_blocker = blocker if blocker and blocker.lower() != "none reported" else None
        recorded_reason = need_text or recorded_blocker or next_text
        row_repo = _token(row.get("repository"))
        planned_at = _stamp(row.get("next_start")) if os_val == "planned" else None
        if planned_at is not None:
            counts["resting"] += 1
            planned_starts.append({"name": name, "at": planned_at})
            if row_repo and row_repo not in project_reasons:
                project_reasons[row_repo] = recorded_reason or "planned to start"
            continue
        if row_repo and row_repo not in project_reasons:
            if recorded_reason:
                project_reasons[row_repo] = recorded_reason
            elif row.get("resting") is True or os_val == "resting":
                project_reasons[row_repo] = "resting"
        if isinstance(os_val, str) and os_val in _UNOWNED_AREA_STATES:
            areas_without_lead.append({
                "name": name, "owner_state": os_val, "has_lead": False,
                "since": _stamp(row.get("ended_at") or row.get("last_report_at")),
                "owner_reason": None, "url": "/fleet#owners",
            })
        elif name != "CTO" and (row.get("owner_kind") in ("turn", "driver") or row.get("state") in ("running", "waiting")) and (
            os_val == "silent" or (os_val == "waits" and isinstance(w_rows := row.get("workers"), list) and len(w_rows) == 0)
        ):
            stalled_areas.append({
                "name": name, "owner_state": str(os_val), "has_lead": True,
                "since": _stamp(row.get("last_report_at") or row.get("since_at")),
                "owner_reason": None, "url": "/fleet#owners",
            })
        if row.get("attention") is True:
            counts["attention"] += 1
        elif os_val == "works" or (os_val is None and row.get("state") == "running"):
            counts["working"] += 1
        elif os_val == "waits" or (os_val is None and row.get("state") == "waiting"):
            counts["waiting"] += 1
        elif os_val == "unowned":
            counts["unowned"] += 1
        elif row.get("resting") is True or os_val == "resting":
            counts["resting"] += 1
        else:
            counts["unknown"] += 1
        # What a coordinator reported before it ended blocks nobody any more.
        has_blocker = bool(row.get("roster_state") == "assigned" and blocker and blocker.lower() != "none reported" and blocker not in wait_whats)
        is_missing = row.get("state") == "missing"
        is_overdue = row.get("report_state") == "overdue"
        is_ended_no_succ = row.get("attention_reason") == "ended_without_successor"
        if row.get("attention") is not True and not has_blocker:
            continue
        late_only = not is_missing and not is_ended_no_succ and not has_blocker and is_overdue
        details = [*([ "ended without a successor"] if is_ended_no_succ else ["not running"] if is_missing else []),
                   *(["late report (overdue)" if late_only else "report overdue"] if is_overdue else []),
                   *([blocker] if has_blocker and blocker else [])]
        who = "CTO" if (is_missing or is_ended_no_succ) else (name if name != "CTO" else "CTO")
        next_step = (
            "The CTO starts a successor" if (is_missing or is_ended_no_succ)
            else "Expected to report in" if late_only
            else "Working on the blocker" if has_blocker
            else "The CTO checks on it"
        )
        items.append({"_tier": 5 if late_only else 1, "kind": "coordinator", "source": "coordinators", "title": name, "who": who,
                      "next_step": next_step,
                      "detail": " · ".join(details) or "needs attention", "url": "/fleet#owners",
                      "project_name": None, "since": _stamp(row.get("last_report_at"))})
    meta["owners"] = counts
    meta["planned_starts"] = sorted(planned_starts, key=lambda x: (x["at"], x["name"].lower()))
    meta["areas_without_lead"] = sorted(areas_without_lead, key=lambda x: x["name"].lower())
    meta["stalled_areas"] = sorted(stalled_areas, key=lambda x: x["name"].lower())
    meta["project_reasons"] = project_reasons
    return meta, items, bool(items) or meta["state"] != "fresh"


def _brief_sign_ins(readers: Any, now: datetime) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Account logins that only a person can repair, from the Monitor's last round over all servers."""
    bound, stored = int(readers.account_logins.TTL_S * 2), readers.account_logins.needed_sign_ins()
    if stored is None:
        return _brief_src("sign_ins", None, bound, now, reason="sign_ins_not_checked_yet"), []
    asked_at, rows = stored
    items = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_srv = row.get("server")
        server = raw_srv if raw_srv == "main" or (isinstance(raw_srv, str) and readers.sanitize.opaque_host_id(raw_srv)) else "another server"
        acct_name = str(row.get("account") or "Account")
        end = _stamp(row.get("expires_at"))
        ended = row.get("logged_in") is not True or end is None or datetime.fromisoformat(end.replace("Z", "+00:00")) <= now
        items.append({"_tier": 0, "kind": "sign_in", "source": "sign_ins", "title": f"{acct_name} on {server}", "who": "Owner",
                      "account": acct_name, "pool_id": readers.subscriptions.POOL_IDS.get(acct_name),
                      "detail": "sign in again" + (", it does not work now" if (ended or end is None) else f" before {end[:10]}, it works until then"),
                      "urgent": ended, "url": "/subscriptions", "project_name": None, "since": None})
    cached_fn = getattr(readers.account_logins, "cached_snapshot", None)
    snap = cached_fn(now) if callable(cached_fn) else None
    coverage_gap = False
    if isinstance(snap, Mapping):
        for group_key in ("accounts", "servers"):
            raw_group = snap.get(group_key)
            if isinstance(raw_group, list) and any(isinstance(r, Mapping) and r.get("logged_in") is None for r in raw_group):
                coverage_gap = True
                break
    return _brief_src(
        "sign_ins", None, bound, now, age_s=max(0.0, (now - asked_at).total_seconds()),
        state="partial" if coverage_gap else None, reason="some_sign_ins_unreadable" if coverage_gap else None,
    ), items


def _is_auto_dep_pr(pr: Mapping[str, Any]) -> bool:
    title = str(pr.get("title") or "")
    head = str(pr.get("head") or pr.get("head_ref") or "")
    return bool(_AUTO_DEP_RE.search(title) or head.lower().startswith(("dependabot/", "renovate/")))


def _brief_prs_and_repos(
    ctx: Any,
    readers: Any,
    monitor: Any,
    now: datetime,
    wait_refs: set[str],
    active_task_ids: frozenset[str] = frozenset(),
    active_pr_urls: frozenset[str] = frozenset(),
    confirmed: frozenset[tuple[str, str]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], int, dict[str, Any], list[str]]:
    prs, bound = readers.prs, int(readers.prs.PULL_REQUESTS_FRESHNESS_BOUND_S)
    confirmed_keys = {k for k, _slug in confirmed} if confirmed is not None else None
    stored = prs.stored_pull_requests(ctx, schedule_refresh=False)
    empty_repos: dict[str, Any] = {"repositories": [], "unattributed_workers": None, "main_ci_problem": False}
    if stored is None:
        return _brief_src("pull_requests", None, bound, now, reason="pull_requests_pending"), [], 0, empty_repos, []
    # Read live_by_repository strictly cache-only (wake=False); git_hygiene_router._live_workers wakes a dormant writer.
    active_reading = readers.delegate.active_snapshot(ctx).read_stored(wake=False)
    live_workers: dict[str, int] | None = None
    running_task_ids: set[str] = set(active_task_ids)
    if active_reading is not None and active_reading[1] <= prs.LIVE_WORKERS_MAX_AGE_S:
        raw_counts = active_reading[0].get("live_by_repository") if isinstance(active_reading[0], dict) else None
        if isinstance(raw_counts, dict):
            live_workers = {k: v for k, v in raw_counts.items() if isinstance(k, str) and type(v) is int}
        raw_tasks = active_reading[0].get("tasks") if isinstance(active_reading[0], dict) else None
        if isinstance(raw_tasks, list):
            for task in raw_tasks:
                if isinstance(task, Mapping) and isinstance(tid := task.get("task_id"), str) and tid:
                    running_task_ids.add(tid)
    payload = prs._with_live_workers(stored[0], live_workers)
    if payload.get("status") != "ok":
        return _brief_src("pull_requests", payload.get("observed_at"), bound, now, reason=f"pull_requests_{_token(payload.get('reason')) or 'unknown'}"), [], 0, empty_repos, []
    items: list[dict[str, Any]] = []
    auto_deps: list[tuple[str, bool]] = []
    private_count, repo_rows, unreadable, main_ci_problem = 0, [], [], False
    open_prs_by_repo: dict[tuple[str, int], dict[str, Any]] = {}
    for row in payload.get("repositories") or []:
        if not isinstance(row, Mapping) or (key := _token(row.get("key"))) is None or key in monitor.hidden:
            continue
        private = row.get("private") is not False or (confirmed_keys is not None and key not in confirmed_keys)
        repo_slug = str(row.get("repository") or "").strip().lower()
        label, main_ci = _repo_label(key, row.get("name"), private, monitor, readers), _token(_map(row.get("default_branch")).get("ci"))
        main_ci_problem = main_ci_problem or main_ci in {"failure", "error"}
        pr_list = row.get("pull_requests") or []
        summary = {
            "key": None if private else key, "name": label, "private": private, "status": _token(row.get("status")) or "unknown",
            "reason": _token(row.get("reason")), "unknown_since": _stamp(row.get("unknown_since")),
            "open": _count(row.get("open_total")), "missing": _count(row.get("missing")),
            "coverage_note": row.get("coverage_note"), "missing_heads": _count(row.get("missing_heads")), "main_ci": main_ci,
            "ci_red": sum(1 for p in pr_list if isinstance(p, Mapping) and p.get("ci") in {"failure", "error"}),
            "live_workers": _count(row.get("live_workers")),
        }
        repo_rows.append(summary)
        if row.get("status") != "ok":
            unreadable.append(label)
            continue
        drafts = held = queued = 0
        for pr in pr_list:
            if not isinstance(pr, Mapping):
                continue
            ci_bad, ms = pr.get("ci") in {"failure", "error"}, pr.get("merge_state")
            draft, on_hold = pr.get("draft") is True, _held(pr)
            drafts += draft
            held += on_hold
            queued += bool(pr.get("queue"))
            if not private and repo_slug and (pr_num := _count(pr.get("number"))) is not None:
                open_prs_by_repo[(repo_slug, pr_num)] = {"number": pr_num, "title": str(pr.get("title") or ""), "created_at": _stamp(pr.get("created_at")), "draft": draft}
            if draft or on_hold:
                continue
            if not (ci_bad or ms in {"blocked", "dirty", "behind"}):
                continue
            # Pull requests whose author is still working on them are not wrong.
            pr_task = pr.get("task_reference")
            pr_url = _safe_url(pr.get("url"))
            if (isinstance(pr_task, str) and pr_task in running_task_ids) or (pr_url and pr_url in active_pr_urls):
                continue
            if private:
                private_count += 1
                continue
            num = _count(pr.get("number"))
            if num and (ref := _ref(f"{row.get('repository')}#{num}")) and ref.lower() in wait_refs:
                continue
            if _is_auto_dep_pr(pr):
                auto_deps.append((label, ci_bad))
                continue
            why = "checks failed" if ci_bad else {"dirty": "merge conflict", "behind": "behind main"}.get(str(ms), "cannot merge")
            needs_repair = ci_bad or ms in {"dirty", "behind"}
            items.append({"_tier": 3 if ci_bad else 4,
                          "kind": "pull_request", "source": "pull_requests", "repository": key,
                          "title": _clean_text(pr.get("title"), readers, max_len=110) or f"PR #{num}",
                          "ref_label": f"#{num}" if num else None, "project_name": label,
                          "who": "Nobody has it yet" if needs_repair else "Waiting for a reviewer",
                          "next_step": "Needs a worker to repair and merge" if needs_repair else "Waiting for review approval",
                          "detail": why,
                          "url": pr_url or "/pull-requests", "since": _stamp(pr.get("created_at"))})
        summary.update(drafts=drafts, held=held, queued=queued)
    if auto_deps:
        dep_repos = list(dict.fromkeys(r for r, _ in auto_deps))
        n = len(auto_deps)
        any_ci, any_merge = any(ci for _, ci in auto_deps), any(not ci for _, ci in auto_deps)
        dep_why = "checks failed / cannot merge" if any_ci and any_merge else ("checks failed" if any_ci else "cannot merge")
        items.append({"_tier": 6, "kind": "dependency_updates", "source": "pull_requests", "count": n,
                      "title": f"{n} automated dependency update{'s' if n != 1 else ''}", "ref_label": None,
                      "project_name": dep_repos[0] if len(dep_repos) == 1 else None,
                      "who": "Technical debt and hygiene", "next_step": "Updates or closes them",
                      "detail": dep_why, "url": "/pull-requests", "since": None})
    reason = "some_repositories_unreadable" if unreadable or payload.get("coverage_partial") else None
    if not reason and any(row["coverage_note"] for row in repo_rows):
        reason = "pull_request_counts_incomplete"
    meta = _brief_src("pull_requests", payload.get("observed_at"), bound, now, state="partial" if reason else None, reason=reason)
    return meta, items, private_count, {
        "repositories": repo_rows, "unattributed_workers": _count(payload.get("live_workers_unattributed")),
        "main_ci_problem": main_ci_problem, "_open_prs_by_repo": open_prs_by_repo,
    }, unreadable


def _brief_planning_blockers(ctx: Any, readers: Any, monitor: Any, now: datetime, wait_refs: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    issues, bound = _map(readers.model_stats.stored_planning(ctx, cache_only=True, monitor=True).get("issues")), int(readers.planning.ISSUE_STALE_S)
    status = issues.get("status")
    if status not in {"ok", "partial", "stale"}:
        return _brief_src("planning", issues.get("observed_at"), bound, now, reason=f"planning_{_token(status) or 'unknown'}"), [], 0
    slug_to_name = {slug.lower(): (monitor.named[k].name if k in monitor.named else k) for k, slug in monitor.active_slugs.items()}
    hidden = {monitor.active_slugs[k].lower() for k in monitor.hidden if k in monitor.active_slugs}
    issue_titles: dict[str, str] = {}
    ms_raw = readers.milestones.stored_milestones(ctx, schedule_refresh=False)
    for r in (ms_raw.get("repositories") if isinstance(ms_raw, Mapping) else None) or []:
        if not isinstance(r, Mapping) or r.get("private") is not False or _token(r.get("key")) in monitor.hidden:
            continue
        r_slug = str(r.get("repository") or "").lower()
        if not r_slug or r_slug in hidden:
            continue
        for m in r.get("milestones") or []:
            for iss in (m.get("issues") if isinstance(m, Mapping) else None) or []:
                if isinstance(iss, Mapping) and (inum := _count(iss.get("number"))) and isinstance(iss.get("title"), str):
                    issue_titles[f"{r_slug}#{inum}"] = iss["title"]
    items, private_count = [], 0
    for row in issues.get("blockers") or []:
        if not isinstance(row, Mapping):
            continue
        if row.get("private") is not False or (ref := _ref(row.get("ref"))) is None:
            private_count += 1
            continue
        slug, _, num = ref.partition("#")
        if slug.lower() in hidden or ref.lower() in wait_refs:
            continue
        proj, total, direct = slug_to_name.get(slug.lower()) or slug.split("/")[-1], _count(row.get("total")), _count(row.get("direct"))
        resolved = _clean_text(row.get("title") or issue_titles.get(ref.lower()), readers, max_len=100)
        items.append({"_tier": 2, "_weight": -(total or 0), "_direct": -(direct or 0),
                      "kind": "issue", "source": "planning", "title": resolved or f"Issue #{num}",
                      "ref_label": f"#{num}" if resolved else None, "project_name": proj, "who": f"{proj} lead",
                      "detail": f"blocks {total} issue{'s' if total != 1 else ''}" if total else "blocks other issues",
                      "url": _safe_url(f"https://github.com/{slug}/issues/{num}") or "/projects", "since": _stamp(row.get("created_at"))})
    state = status if status in {"partial", "stale"} else None
    return _brief_src("planning", issues.get("observed_at"), bound, now, state=state, reason=f"planning_{state}" if state else None), items, private_count


def _brief_credit_rows(
    ctx: Any,
    readers: Any,
    now: datetime,
    rows: Mapping[str, Mapping[str, Any]],
    config: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], Mapping[str, Any]]:
    """Build cached prepaid credit rows (including Google AI plan a/b) without starting probes."""
    ai, subs = readers.ai_accounts, readers.subscriptions
    stored = readers.state_helpers.cache_get_stored(readers.state_helpers.ctx_scoped_ttl_key(ctx, ai._SCHEMA))
    local = stored[0] if stored is not None and isinstance(stored[0], dict) else None
    credit_models = config["credit_pools"] if config is not None else (local or {}).get("credit_models", {})
    credit_statuses = dict((local or {}).get("credits") or {})
    credit_rows: list[dict[str, Any]] = []
    for pool, model in credit_models.items():
        acct = rows.get(model.get("account", ""), {})
        if model.get("enabled") and model.get("reading") == "plan_credits":
            credit_statuses[pool] = subs.credit_pool_status(pool, model, acct, now=now, readings=subs.READINGS)
        if not isinstance(data := credit_statuses.get(pool), Mapping):
            continue
        unit = ai.panel_values.choice(data.get("unit"), subs.CREDIT_UNITS)
        if model.get("reading") == "plan_credits":
            rd, cr = _map(acct.get("reading")), _map(acct.get("credits"))
            bal = ai._nonnegative(cr.get("balance")) if rd.get("status") == "fresh" and cr.get("status") == "ok" and cr.get("unit") == unit else None
            credit_rows.append({**ai._credit(pool, data["account"], unit, left=ai._figure(bal, "provider", rd.get("read_at")),
                                             expiry=ai._figure(data.get("target_at"), "estimate", (local or {}).get("observed_at") or _stamp(now.isoformat()))), "kind": "plan_credits"})
        elif local is not None:
            lb = data.get("spend_lower_bound") is True
            row = ai._credit(pool, data["account"], unit,
                             spent=ai._figure(None if lb and not data.get("usage_usd") else ai._nonnegative(data.get("usage_usd")), "estimate", local["observed_at"]),
                             left=ai._figure(None if lb else ai._nonnegative(data.get("balance")), "estimate", local["observed_at"]),
                             expiry=ai._figure(data.get("target_at"), "estimate", local["observed_at"]))
            if lb:
                row["spent_lower_bound"] = True
            if data.get("pace_reason"):
                row["pace_reason"] = data.get("pace_reason")
            credit_rows.append(row)
    gemini_local = _map((local or {}).get("gemini"))
    for account_key, gdata in gemini_local.items():
        if not isinstance(account_key, str) or not isinstance(gdata, Mapping):
            continue
        valid_through = subs._plan_day(gdata.get("valid_until"))
        observed_at = gdata.get("fetched_at")
        valid = valid_through is not None and valid_through.date() >= now.date()
        expires_at = None
        if valid_through is not None and valid_through.date() < date.max:
            expires_at = ai.panel_values.isoformat_z(valid_through + timedelta(days=1))  # not-a-parameter: inclusive valid_until date ends at next UTC midnight
        spent = ai._nonnegative(gdata.get("usage_usd")) if valid else None
        left = ai._nonnegative(gdata.get("estimated_remaining_usd")) if valid else None
        credit_rows.append(ai._credit(
            f"gemini:{account_key}:api_credit", f"Google AI plan {account_key}", "USD",
            spent=ai._figure(spent, "estimate", observed_at),
            left=ai._figure(left, "estimate", observed_at),
            expiry=ai._figure(expires_at, "estimate", observed_at),
        ))
    # Cache-only prepaid API snapshots: get_api_accounts_snapshot() can call trigger_api_account_background_refresh().
    api_snaps = {p: readers.sub_usage._api_account_snapshot(p) for p in readers.sub_usage.API_ACCOUNT_PROVIDERS}
    credit_rows.extend(ai._other_credits(api_snaps))
    return credit_rows, credit_statuses, credit_models


def _brief_pace_credit_rows(
    ctx: Any,
    readers: Any,
    credit_rows: list[dict[str, Any]],
    credit_models: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Ensure brief.pace shows 'not measured' for configured pools & Google AI plans when ai_accounts cache is cold."""
    ai, subs = readers.ai_accounts, readers.subscriptions
    stored = readers.state_helpers.cache_get_stored(readers.state_helpers.ctx_scoped_ttl_key(ctx, ai._SCHEMA))
    if stored is not None and isinstance(stored[0], dict):
        return credit_rows
    out = list(credit_rows)
    seen = {str(r.get("id") or "") for r in out}
    for pool, model in credit_models.items():
        if pool in seen or not isinstance(model, Mapping) or not model.get("enabled"):
            continue
        acct_name = model.get("account")
        if not isinstance(acct_name, str) or not acct_name:
            continue
        unit = ai.panel_values.choice(model.get("unit"), subs.CREDIT_UNITS) or "USD"
        out.append(ai._credit(
            pool, acct_name, unit,
            left=ai._figure(None, "unknown", None),
            expiry=ai._figure(None, "unknown", None),
        ))
        seen.add(pool)
    for account_key in ("a", "b"):  # not-a-parameter: Google AI plan slots shown as unmeasured while local cache warms
        cid = f"gemini:{account_key}:api_credit"
        if cid not in seen:
            out.append(ai._credit(
                cid, f"Google AI plan {account_key}", "USD",
                spent=ai._figure(None, "unknown", None),
                left=ai._figure(None, "unknown", None),
                expiry=ai._figure(None, "unknown", None),
            ))
    return out


def _limit_reading_fault(item: Mapping[str, Any], credits: Mapping[str, Mapping[str, Any]], max_age: float) -> str | None:
    """A fresh observation can be useful even when it cannot support a forecast."""
    reason = item.get("reason")
    if not _stamp(item.get("reading_at")) or item.get("reading_source") not in ("provider", "estimate"):
        return "no_reading"
    if item.get("window") == "session" and reason == "reset_unknown" and item.get("left_pct") is not None:
        return None
    if item.get("window") == "credit" and item.get("unit"):
        if reason == "lower_bound_spend":
            # A lower bound can deliberately withhold the balance. Require an actual spend observation.
            spent = _map(credits[item["id"]].get("spent"))
            age = spent.get("age_s")
            if spent.get("value") is None or not isinstance(age, (int, float)) or age < 0:
                return "no_reading"
            return "stale_reading" if age > max_age else None
        if item.get("balance") is not None:
            if reason == "no_expiry" and item.get("comes_back_kind") is None:
                return None
            if reason == "burn_rate_not_measured" and item.get("comes_back_at"):
                return None
    return str(reason or "some_limits_unknown")


def _brief_running_out(
    ctx: Any,
    readers: Any,
    now: datetime,
    *,
    snapshot: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    pool_states: Mapping[str, Mapping[str, Any]] | None = None,
    credit_bundle: tuple[list[dict[str, Any]], dict[str, Any], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    ai, subs = readers.ai_accounts, readers.subscriptions
    if snapshot is None:
        snapshot = subs.subscriptions_snapshot(now=now)
    if config is None:
        config = subs.pace_config_or_none()
    if pool_states is None:
        pool_states = subs.pool_statuses(snapshot, config=config, now=now, readings=subs.READINGS)
    rows = {r["account"]: r for p in snapshot.get("providers") or [] for r in p.get("accounts") or [] if isinstance(r, dict) and isinstance(r.get("account"), str)}
    credit_rows, credit_statuses, credit_models = (
        _brief_credit_rows(ctx, readers, now, rows, config) if credit_bundle is None else credit_bundle
    )
    limits = ai.build_limits(account_rows=rows, active_pools=subs.shown_pool_ids(),
                             pool_states=pool_states,
                             credit_rows=credit_rows, credit_statuses=credit_statuses, credit_models=credit_models,
                             thresholds=(config or {}).get("unspent_headroom"), now=now)
    stamps = [st for k in ("runs_out", "unspent", "fine", "unknown") for i in limits[k] if (st := _stamp(i.get("reading_at")))]
    credits = {row["id"]: row for row in credit_rows}
    fault = next((gap for item in limits["unknown"] if (gap := _limit_reading_fault(item, credits, subs.STALE_AFTER_S))), None)
    if config is None:
        fault = "limit_config_unavailable"
    elif not stamps:
        fault = "no_limit_reading"
    meta = _brief_src("ai_accounts", min(stamps) if stamps else None, int(subs.STALE_AFTER_S), now,
                      reason=fault, state="partial" if fault and stamps else None)
    routed_pools = set((config or {}).get("subscription_pools") or ())

    def _is_primary_routed(item: Mapping[str, Any]) -> bool:
        if item.get("window") == "credit":
            return False
        pool_id = str(item.get("pool_id") or "")
        if config is not None:
            return pool_id in routed_pools
        return True

    runs_out_sorted = [
        {**item, "routed_primary": _is_primary_routed(item)}
        for item in sorted(
            limits["runs_out"],
            key=lambda i: (
                0 if _is_primary_routed(i) else 1,
                0 if i.get("exhausted") else 1,
                i["runs_out_in_s"] if i.get("runs_out_in_s") is not None else math.inf,
                -(i.get("shortfall_s") or 0),
                i.get("id") or "",
            ),
        )
    ]
    unspent_tagged = [{**item, "routed_primary": _is_primary_routed(item)} for item in limits["unspent"]]
    ranked = [*runs_out_sorted, *unspent_tagged]
    unmeasured_weekly = sorted({
        name
        for name, pool_id in subs.shown_pool_ids().items()
        if (config is None or pool_id in routed_pools)
        and (row := rows.get(name, {})) is not None
        and _map(row.get("plan")).get("ended") is not True
        and (
            _map(row.get("reading")).get("status") != "fresh"
            or _map(row.get("weekly")).get("status") != "ok"
            or subs._window_used_pct(_map(row.get("weekly"))) is None
        )
    })
    unforecast_primary_count = sum(
        1 for item in limits["unknown"]
        if isinstance(item, Mapping)
        and item.get("window") == "weekly"
        and _is_primary_routed(item)
        and str(item.get("account") or "") not in unmeasured_weekly
    )
    return {**meta, "lead": runs_out_sorted[0] if runs_out_sorted else limits["lead"], "items": ranked[:20], "total": len(ranked),
            "runs_out_count": len(limits["runs_out"]), "unspent_count": len(limits["unspent"]),
            "fine_count": len(limits["fine"]), "unknown_count": len(limits["unknown"]),
            "unmeasured_weekly_accounts": unmeasured_weekly,
            "unforecast_primary_count": unforecast_primary_count,
            "unknown_items": limits["unknown"][:5], "more_url": "/subscriptions"}


def _brief_delivered(ctx: Any, readers: Any, monitor: Any, confirmed: frozenset[tuple[str, str]], now: datetime) -> dict[str, Any]:
    from .panel_values import timestamp  # noqa: PLC0415 - server reader only

    ms = readers.milestones
    history = _map(ms.stored_milestones(ctx, schedule_refresh=False).get("history"))
    h_bound, h_obs = int(ms.HISTORY_FRESHNESS_BOUND_SECONDS), _stamp(history.get("observed_at"))
    items: list[dict[str, Any]] = []
    unreadable: list[str] = []
    public_by_project: dict[str, int] = {}
    total_24h, private_24h, covered_repos = 0, 0, 0
    if history.get("status") == "pending" or h_obs is None:
        h_meta = _brief_src("milestones_history", None, h_bound, now, reason=f"milestones_history_{_token(history.get('status')) or 'pending'}")
    else:
        cutoff = datetime.fromisoformat(h_obs.replace("Z", "+00:00")) - timedelta(hours=24)
        for repo in history.get("repositories") or []:
            if not isinstance(repo, Mapping) or (key := _token(repo.get("key"))) is None or key in monitor.hidden:
                continue
            private = repo.get("private") is not False
            label, n24 = _repo_label(key, repo.get("name"), private, monitor, readers), _count(repo.get("landed_24h_total"))
            if repo.get("status") != "ok" or repo.get("covered") is not True or n24 is None:
                unreadable.append(label)
                continue
            covered_repos, total_24h = covered_repos + 1, total_24h + n24
            if private:
                private_24h += n24
                continue
            if n24 > 0:
                public_by_project[label] = public_by_project.get(label, 0) + n24
            for pr in repo.get("landed_recently") or []:
                if not isinstance(pr, Mapping) or (at := _stamp(pr.get("merged_at"))) is None or datetime.fromisoformat(at.replace("Z", "+00:00")) < cutoff:
                    continue
                num = _count(pr.get("number"))
                items.append({"kind": "pr", "source": "milestones_history", "project": label,
                              "project_key": monitor.named[key].key if key in monitor.named else None, "number": num,
                              "title": _clean_text(pr.get("title"), readers, max_len=110) or f"PR #{num}",
                              "url": _safe_url(pr.get("url")) or "/projects", "at": at})
        h_meta = (
            _brief_src("milestones_history", h_obs, h_bound, now, reason="all_repositories_unreadable") if covered_repos == 0 and unreadable
            else _brief_src("milestones_history", h_obs, h_bound, now, state="stale", reason="milestones_history_stale") if history.get("stale") is True
            else _brief_src("milestones_history", h_obs, h_bound, now, state="partial", reason="some_repositories_unreadable") if unreadable or history.get("status") == "partial"
            else _brief_src("milestones_history", h_obs, h_bound, now)
        )
    j_bound, journal_count = int(readers.journal.JOURNAL_FRESHNESS_BOUND_S), 0
    j_meta = _brief_src("journal", None, j_bound, now, reason="journal_not_cached")
    with readers.journal._JOURNAL_HTTP_CACHE_LOCK:
        cached = [(ts, val) for k, (ts, val) in readers.journal._JOURNAL_HTTP_CACHE.items()
                  if len(k) >= 4 and k[1] is None and k[2] is None and k[3] in {"24h", "7d", "30d", "all"}]
    if cached:
        j_payload = max(cached, key=lambda pair: pair[0])[1]
        j_avail = j_payload.get("availability")
        if j_avail is not None and j_avail != "available":
            j_meta = _brief_src("journal", None, j_bound, now, reason=f"journal_{_token(j_avail) or 'unavailable'}")
        else:
            j_raw_meta = _brief_src("journal", j_payload.get("observed_at"), j_bound, now)
            if j_raw_meta["state"] == "fresh":
                raw_projects = j_payload.get("projects") or []
                raw_entries = j_payload.get("entries") or []
                visible = readers.journal._monitor_journal_projects(raw_projects, monitor, confirmed)
                visible_entries = [e for e in raw_entries if isinstance(e, Mapping) and e.get("project") in visible]
                cutoff = now - timedelta(hours=24)
                # The CLI orders all event types by occurred_at descending, then id descending.
                oldest = None
                j_partial = (
                    j_payload.get("coverage_partial") is True
                    or not isinstance(j_payload.get("entries"), list)
                    or len(visible_entries) != len(raw_entries)
                    or (j_payload.get("total") not in (None, 0) and len(visible) != len(raw_projects))
                )
                for e in visible_entries:
                    at = timestamp(e.get("occurred_at"))
                    if not at or "T" not in at or not isinstance(e.get("type"), str):
                        j_partial = True
                        continue
                    occurred = datetime.fromisoformat(at)
                    oldest = min(oldest, occurred) if oldest else occurred
                    if e["type"] in {"decision", "applied"} and occurred >= cutoff:
                        proj_row = visible[e["project"]]
                        journal_count += 1
                        public_by_project[proj_row["label"]] = public_by_project.get(proj_row["label"], 0) + 1
                        items.append({"kind": e["type"], "source": "journal", "project": proj_row["label"], "project_key": proj_row["key"],
                                      "number": None, "title": _clean_text(e.get("headline"), readers, max_len=110) or e["type"], "url": "/journal", "at": at})
                j_truncated = j_payload.get("next_offset") is not None and (oldest is None or oldest > cutoff)
                if j_truncated or j_partial:
                    j_meta = {
                        **j_raw_meta,
                        "state": "partial",
                        "reason": "journal_partial" if j_partial else "journal_truncated",
                    }
                else:
                    j_meta = j_raw_meta
            else:
                j_meta = j_raw_meta
    items.sort(key=lambda i: i.get("at") or "", reverse=True)
    by_project: list[dict[str, Any]] = [
        {"project": label, "count": count, "private": False}
        for label, count in public_by_project.items()
        if count > 0
    ]
    if private_24h > 0:
        by_project.append({"project": "Private work", "count": private_24h, "private": True})
    by_project.sort(key=lambda r: (-r["count"], r["project"].lower()))
    sources = {"milestones_history": h_meta, "journal": j_meta}
    comb = _combine_brief(sources)
    return {**comb, "sources": sources, "total_24h": total_24h + journal_count if covered_repos > 0 else None,
            "journal_24h_total": journal_count if j_meta["state"] in {"fresh", "partial"} else None,
            "private_24h_total": private_24h, "by_project": by_project if covered_repos > 0 else [],
            "unreadable_repositories": unreadable, "items": items[:20], "more_url": "/projects"}


def _strip_commit_prefix(text: str) -> str:
    return _COMMIT_PREFIX_RE.sub("", text).strip() or text


def _brief_prompt_surprises(ctx: Any, readers: Any, owner_waits_payload: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Surprises of the regular prompts waiting for the owner's word or never shown yet."""
    bound, key = int(_PROMPTS_FRESH_S), readers.state_helpers.ctx_scoped_ttl_key(ctx, "prompts", "v1")
    try:
        waits_data = owner_waits_payload if isinstance(owner_waits_payload, Mapping) else {"availability": "unavailable"}
        computed = readers.state_helpers.cache_get_or_compute(
            key, readers.prompts.CACHE_S, lambda: readers.prompts.view(ctx.roots.batch_state_dir, now, waits=lambda: waits_data),
        )
        answer: Mapping[str, Any] | None = computed if isinstance(computed, Mapping) else None
    except readers.prompts.calendar.CalendarError as exc:
        return {**_brief_src("regular_prompts", None, bound, now, reason=f"prompts_{_token(exc.code) or 'unreadable'}"), "total": None, "items": [], "more_url": "/prompts"}
    if not isinstance(answer, Mapping):
        return {**_brief_src("regular_prompts", None, bound, now, reason="prompts_unreadable"), "total": None, "items": [], "more_url": "/prompts"}
    meta, surprises = _brief_src("regular_prompts", answer.get("as_of"), bound, now), answer.get("surprises")
    if surprises is None:
        return {**meta, "total": 0 if meta["state"] != "unknown" else None, "items": [], "more_url": "/prompts"}
    if not isinstance(surprises, Mapping) or surprises.get("readable") is False:
        return {**_brief_src("regular_prompts", answer.get("as_of"), bound, now, reason="prompt_surprises_unreadable"), "total": None, "items": [], "more_url": "/prompts"}
    items = []
    for row in surprises.get("shown") or []:
        if not isinstance(row, Mapping) or row.get("verdict") or row.get("status") == "running":
            continue
        priv, rep = row.get("private") is True, row.get("reported") is True
        day_raw = row.get("day")
        items.append({
            "kind": "needs_verdict" if rep else "unshown",
            "title": None if (priv or not rep) else _clean_text(row.get("title"), readers, max_len=120),  # not-a-parameter: UI text clamp (#3973)
            "project": None if priv else _clean_text(row.get("project"), readers, max_len=80),  # not-a-parameter: UI text clamp (#3973)
            "private": priv, "day": str(day_raw)[:10] if isinstance(day_raw, str) and len(day_raw) >= 10 else None, "url": "/prompts",
        })
    items.sort(key=lambda s: (0 if s["kind"] == "needs_verdict" else 1, s["day"] or ""))
    nv = sum(1 for s in items if s["kind"] == "needs_verdict")
    return {
        **meta, "total": len(items) if meta["state"] != "unknown" else None,
        "needs_verdict_total": nv if meta["state"] != "unknown" else None,
        "unshown_total": (len(items) - nv) if meta["state"] != "unknown" else None,
        "items": items[:_HOME_BRIEF_ITEMS_LIMIT], "more_url": "/prompts",
    }


def _stored_pages_snapshot(ctx: Any, readers: Any, now: datetime) -> tuple[Mapping[str, Any], float] | None:
    if not readers.snapshot_store.is_snapshot_serve_mode(ctx):
        stored = readers.page_life_router.stored_snapshot(ctx, schedule_refresh=False)
        if stored is not None and isinstance(stored[0], Mapping):
            return (stored[0], stored[1])
    reader = readers.snapshot_store.get_snapshot_reader(ctx)
    rec = reader.read_page_view("list") or reader.read_snapshot("state:pages:v1")
    if rec is not None and not rec.unavailable and rec.status_code == 200:
        try:
            parsed = json_depth.loads(rec.body, max_depth=32)  # not-a-parameter: JSON nesting guard (#3973)
        except (ValueError, RecursionError):
            return None
        return (parsed, max(0.0, now.timestamp() - rec.collected_at)) if isinstance(parsed, Mapping) else None
    return None


def _iter_stored_pages(snapshot: Mapping[str, Any]) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    pages_val = snapshot.get("pages")
    if isinstance(pages_val, list):
        raw_states = snapshot.get("row_states")
        states: list[Any] = raw_states if isinstance(raw_states, list) else []
        return [
            (p, states[idx] if isinstance(idx := p.get("row_state"), int) and 0 <= idx < len(states) and isinstance(states[idx], Mapping) else p)
            for p in pages_val if isinstance(p, Mapping)
        ]
    pages_map = pages_val if isinstance(pages_val, Mapping) else snapshot.get("page_index")
    return [(p, p) for p in pages_map.values() if isinstance(p, Mapping)] if isinstance(pages_map, Mapping) else []


def _public_content_site() -> str | None:
    try:
        from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_active_fleet_repo  # noqa: PLC0415

        host = resolve_active_fleet_repo("public").active_github.partition("/")[2]
        return f"https://{host}" if host.endswith(".github.io") else None
    except (FleetRepoError, ImportError, OSError, RuntimeError):
        return None


def _page_unread_by_owner(page: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
    if (state.get("plan_status") or page.get("plan_status")) in ("planned_without_files", "coverage"):
        return False
    steps = state.get("steps")
    if isinstance(steps, list):
        return any(
            isinstance(s, Mapping) and s.get("id") == "owner_read"
            and isinstance(st := s.get("status"), str) and st in _UNREAD_OWNER_STEP_STATES
            for s in steps
        )
    if any(isinstance(raw := state.get(f, page.get(f)), list) and "owner_read" in raw for f in ("missing_steps", "invalid_steps", "attention_steps")):
        return True
    return _map(state.get("next_action") or page.get("next_action")).get("step_id") == "owner_read"


def _stored_journal_payload(ctx: Any, readers: Any) -> tuple[Mapping[str, Any] | None, str | None]:
    if not readers.snapshot_store.is_snapshot_serve_mode(ctx):
        with readers.journal._JOURNAL_HTTP_CACHE_LOCK:
            cached = [(0 if k[3] == "24h" else 1, ts, str(k[3]), val) for k, (ts, val) in readers.journal._JOURNAL_HTTP_CACHE.items()
                      if len(k) >= 4 and k[1] is None and k[2] is None and k[3] in {"24h", "7d", "30d", "all"}]
        if cached:
            _, _, since_key, best = max(cached, key=lambda row: (row[0], row[1]))
            return (best, _token(_map(best.get("filters")).get("since")) or since_key) if isinstance(best, Mapping) else (None, None)
    reader = readers.snapshot_store.get_snapshot_reader(ctx)
    for snap_key in ("journal:monitor", "journal:default", "journal:monitor:24h:100"):
        rec = reader.read_snapshot(snap_key)
        if rec is None or rec.unavailable or rec.status_code != 200:
            continue
        try:
            parsed = json_depth.loads(rec.body, max_depth=32)  # not-a-parameter: JSON nesting guard (#3973)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, Mapping):
            since_val = _token(_map(parsed.get("filters")).get("since")) or ("24h" if snap_key == "journal:monitor:24h:100" else "7d")
            return parsed, since_val
    return None, None


def _brief_page_history_and_new(ctx: Any, readers: Any, monitor: Any, confirmed: frozenset[tuple[str, str]], now: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build unread_lessons and new_since_yesterday (<=25 items) from stored page history and journal."""
    from .panel_values import timestamp  # noqa: PLC0415 - server reader only

    p_bound, stored_pages = int(readers.page_life_router.STALE_AFTER_SECONDS), _stored_pages_snapshot(ctx, readers, now)
    yesterday_day = (now.astimezone(UTC).date() - timedelta(days=1)).isoformat()  # not-a-parameter: calendar yesterday (#3973)
    yesterday_dt = datetime(now.year, now.month, now.day, tzinfo=UTC) - timedelta(days=1)  # not-a-parameter: calendar yesterday (#3973)
    unread_count, page_items = 0, []
    if stored_pages is None:
        pages_meta = _brief_src("page_history", None, p_bound, now, reason="page_life_not_ready")
    elif stored_pages[0].get("availability") != "ok":
        pages_meta = _brief_src("page_history", stored_pages[0].get("collected_at"), p_bound, now, reason=_token(stored_pages[0].get("reason")) or "page_life_unavailable")
    else:
        snap, age_s = stored_pages
        pages_meta, content_site = _brief_src("page_history", snap.get("collected_at"), p_bound, now, age_s=age_s), _public_content_site()
        for page, state in _iter_stored_pages(snap):
            if _page_unread_by_owner(page, state):
                unread_count += 1
            if (state.get("plan_status") or page.get("plan_status")) == "coverage":
                continue
            sel = _map(_map(page.get("versions")).get("selected"))
            sel_ver, sel_date = sel.get("version"), sel.get("date")
            if not (isinstance(sel_ver, str) and sel_ver.strip() and isinstance(sel_date, str) and len(sel_date) >= 10 and sel_date[:10] >= yesterday_day):
                continue
            pub_at = _stamp(page.get("published_at"))
            at_val = pub_at if (pub_at and datetime.fromisoformat(pub_at.replace("Z", "+00:00")) >= yesterday_dt) else sel_date[:10]
            kind, slug, raw_url = str(page.get("kind") or ""), str(page.get("slug") or ""), page.get("url")
            direct = _safe_page_url(_map(_map(state.get("places")).get("public_site")).get("url"), content_site) or _safe_page_url(raw_url, content_site)
            if direct is None and content_site and isinstance(raw_url, str) and raw_url.startswith("/") and not raw_url.startswith("//"):
                direct = _safe_page_url(f"{content_site}{raw_url}", content_site)
            page_items.append({
                "kind": "page", "page_kind": kind or None,
                "title": _clean_text(page.get("title") or slug.replace("-", " "), readers, max_len=120) or slug or "Untitled page",  # not-a-parameter: UI text clamp (#3973)
                "what_changed": _clean_text(sel.get("change"), readers, max_len=160), "version": sel_ver.strip(), "at": at_val,  # not-a-parameter: UI text clamp (#3973)
                "url": direct or (f"/pages?page={quote(f'{kind}/{slug}', safe='/')}" if kind and slug else "/pages"),
            })
    unread_lessons = {**pages_meta, "total": unread_count if pages_meta["state"] != "unknown" else None, "url": "/pages"}

    j_bound, (j_payload, j_window), journal_items = int(readers.journal.JOURNAL_FRESHNESS_BOUND_S), _stored_journal_payload(ctx, readers), []
    confirmed_slugs = {slug.lower() for _k, slug in confirmed}
    proj_key_to_reg = {p.key: reg_key for reg_key, p in monitor.named.items()}
    if j_payload is None:
        j_meta = _brief_src("journal", None, j_bound, now, reason="journal_not_cached")
    elif j_payload.get("availability") not in (None, "available"):
        j_meta = _brief_src("journal", None, j_bound, now, reason=f"journal_{_token(j_payload.get('availability')) or 'unavailable'}")
    else:
        j_raw_meta = _brief_src("journal", j_payload.get("observed_at"), j_bound, now)
        if j_raw_meta["state"] != "unknown":
            raw_projects, raw_entries = j_payload.get("projects") or [], j_payload.get("entries") or []
            if "monitor" in j_payload:
                visible: dict[str, dict[str, Any]] = {}
                for r in raw_projects:
                    if not isinstance(r, Mapping) or not isinstance(pkey := r.get("key"), str) or r.get("private") is True:
                        continue
                    if pkey in ("fleet", "repo:fleet"):
                        visible[pkey] = {"label": str(r.get("label") or "Fleet"), "repository": None}
                        continue
                    reg_key = proj_key_to_reg.get(pkey) or (pkey[5:] if pkey.startswith("repo:") else pkey)
                    slug = monitor.active_slugs.get(reg_key)
                    if reg_key not in monitor.hidden and slug is not None and (reg_key, slug) in confirmed:
                        visible[pkey] = {"label": str(r.get("label") or reg_key), "repository": reg_key}
            else:
                proj_map = readers.journal._monitor_journal_projects(raw_projects, monitor, confirmed)
                visible = {rk: {"label": row["label"], "repository": None if rk == "fleet" else rk} for rk, row in proj_map.items()}
            visible_entries = [e for e in raw_entries if isinstance(e, Mapping) and e.get("project") in visible]
            oldest, j_partial = None, (j_payload.get("coverage_partial") is True or not isinstance(j_payload.get("entries"), list)
                                       or len(visible_entries) != len(raw_entries) or (j_payload.get("total") not in (None, 0) and len(visible) != len(raw_projects)))
            for e in visible_entries:
                at = timestamp(e.get("occurred_at"))
                if not at or "T" not in at or not isinstance(e.get("type"), str):
                    j_partial = True
                    continue
                occurred = datetime.fromisoformat(at)
                oldest = min(oldest, occurred) if oldest else occurred
                if e["type"] != "landed" or occurred < yesterday_dt:
                    continue
                first_link = next(
                    ((_clean_text(lnk.get("label"), readers, max_len=60) or "Open", u)  # not-a-parameter: UI text clamp (#3973)
                     for lnk in (e.get("links") or []) if isinstance(lnk, Mapping)
                     and (u := _safe_url(lnk.get("url"))) and (gh_slug := _github_url_slug(u)) is not None
                     and gh_slug in confirmed_slugs and gh_slug not in monitor.hidden_slugs),
                    None,
                )
                if first_link is not None:
                    journal_items.append({
                        "kind": "journal", "project": visible[e["project"]]["label"], "repository": visible[e["project"]]["repository"],
                        "title": _strip_commit_prefix(_clean_text(e.get("headline"), readers, max_len=120) or "Landed change"),  # not-a-parameter: UI text clamp (#3973)
                        "what_changed": None, "version": None, "link_label": first_link[0], "at": at, "url": first_link[1],
                    })
            j_trunc = j_payload.get("next_offset") is not None and (oldest is None or oldest > yesterday_dt)
            window_short = j_window == "24h" and (now - timedelta(hours=24)) > yesterday_dt  # not-a-parameter: 24h journal window coverage check (#3973)
            j_incomplete = bool(j_trunc or j_partial or window_short)
            if j_incomplete:
                reason = "journal_partial" if j_partial else ("journal_truncated" if j_trunc else "journal_window_shorter_than_yesterday")
                j_meta = {**j_raw_meta, "coverage_incomplete": True,
                          **({"state": "partial", "reason": reason} if j_raw_meta["state"] == "fresh" else {})}
            else:
                j_meta = {**j_raw_meta, "coverage_incomplete": False}
        else:
            j_meta = j_raw_meta

    combined_items = [*page_items, *journal_items]
    combined_items.sort(key=lambda item: (f"{s}T23:59:59Z" if len(s := str(item.get("at") or "")) == 10 else s, str(item.get("title") or "").lower()), reverse=True)
    sources = {"pages": pages_meta, "journal": j_meta}
    j_complete = j_meta["state"] in ("fresh", "stale") and not j_meta.get("coverage_incomplete")
    both_complete = pages_meta["state"] in ("fresh", "stale") and j_complete
    return unread_lessons, {
        **_combine_brief(sources), "sources": sources, "total": len(combined_items) if both_complete else None,
        "pages_total": len(page_items) if pages_meta["state"] in ("fresh", "stale") else None,
        "journal_total": len(journal_items) if j_complete else None,
        "items": combined_items[:_HOME_BRIEF_ITEMS_LIMIT], "more_url": "/pages",
    }


_PAGE_KIND_ALIAS: dict[str, str] = {"bio": "life", "hist": "history"}
_WAITING_KIND_META: dict[str, tuple[str, str, str, int]] = {
    "a1": ("A1 lessons", "A1 lesson", "/pages", 0), "a2": ("A2 lessons", "A2 lesson", "/pages", 1),
    "b1": ("B1 lessons", "B1 lesson", "/pages", 2), "b2": ("B2 lessons", "B2 lesson", "/pages", 3),
    "c1": ("C1 lessons", "C1 lesson", "/pages", 4), "c2": ("C2 lessons", "C2 lesson", "/pages", 5),
    "life": ("lives", "life", "/pages", 10), "history": ("history pages", "history page", "/pages", 11),
    "lit": ("literature pages", "literature page", "/pages", 12),
}


def waiting_written_pages(
    pages_snapshot: Mapping[str, Any], page_live_overview: Mapping[str, Any],
    open_prs_by_number: Mapping[int, Mapping[str, Any]], *, page_live_pulls: tuple[Any, ...] = (),
) -> dict[str, Any]:
    """Count offline pages linked to non-source-pack open PRs in page-live's ``pulls`` map (#3973)."""
    pages_by_key: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {
        f"{_PAGE_KIND_ALIAS.get(k, k)}/{sl}": (p, st) for p, st in _iter_stored_pages(pages_snapshot)
        if (k := str(p.get("kind") or "").strip().lower()) and (sl := str(p.get("slug") or "").strip())
    }
    pr_created = {int(n): _stamp(pr.get("created_at")) for n, pr in open_prs_by_number.items() if isinstance(pr, Mapping)}
    pr_titles = {int(n): str(pr.get("title") or "") for n, pr in open_prs_by_number.items() if isinstance(pr, Mapping)}
    for pull in page_live_pulls:
        if isinstance(n := getattr(pull, "number", None), int):
            pr_titles[n] = str(getattr(pull, "title", "") or "")
    raw_pulls = page_live_overview.get("pulls")
    pulls_map: Mapping[str, Any] = raw_pulls if isinstance(raw_pulls, Mapping) else {}
    counts: dict[str, int] = {}
    seen_pages: set[str] = set()
    oldest_at: str | None = None
    for raw_key, raw_nums in pulls_map.items():
        if not isinstance(raw_key, str) or "/" not in raw_key or not isinstance(raw_nums, list):
            continue
        k, _, sl = raw_key.partition("/")
        kind_l, slug_s = _PAGE_KIND_ALIAS.get(k.strip().lower(), k.strip().lower()), sl.strip()
        if not kind_l or not slug_s:
            continue
        canon_key = f"{kind_l}/{slug_s}"
        if canon_key in seen_pages:
            continue
        if (entry := pages_by_key.get(canon_key)) is not None:
            ps = _map(_map(entry[1].get("places")).get("public_site"))
            if ps.get("public") is True or ps.get("state") == "public" or entry[0].get("published") is True:
                continue
        qual = [n for n in raw_nums if isinstance(n, int) and "source pack" not in pr_titles.get(n, "").lower()]
        if not qual:
            continue
        seen_pages.add(canon_key)
        counts[kind_l] = counts.get(kind_l, 0) + 1
        for n in qual:
            if (created := pr_created.get(n)) is not None and (oldest_at is None or created < oldest_at):
                oldest_at = created
    by_kind = [
        {"kind": k, "label": m[0], "singular": m[1], "count": cnt, "url": m[2]}
        for k, cnt in sorted(counts.items(), key=lambda kv: (_WAITING_KIND_META.get(kv[0], ("", "", "", 50))[3], -kv[1], kv[0]))
        for m in [_WAITING_KIND_META.get(k, (f"{k} pages", f"{k} page", "/pages", 50))]
    ]
    return {"total": sum(g["count"] for g in by_kind), "by_kind": by_kind, "oldest_at": oldest_at, "url": by_kind[0]["url"] if by_kind else "/pages"}


def _stored_page_live(ctx: Any, readers: Any) -> tuple[Mapping[str, Any] | None, tuple[Any, ...]]:
    live_fn = getattr(readers.page_live, "live", None)
    if not callable(live_fn):
        return None, ()
    live_obj = live_fn(ctx)
    ov = live_obj.overview() if hasattr(live_obj, "overview") else None
    gh = getattr(live_obj, "_github", None)
    return (ov if isinstance(ov, Mapping) else None), (tuple(getattr(gh, "pulls", ()) or ()) if gh is not None else ())


def _brief_stands_still(
    ctx: Any, readers: Any, coord_meta: Mapping[str, Any], areas_without_lead: list[dict[str, Any]],
    stalled_areas: list[dict[str, Any]], project_reasons: Mapping[str, str], running: Mapping[str, Any],
    repo_status: Mapping[str, Any], open_prs_by_number: Mapping[int, Mapping[str, Any]], monitor: Any, needs: Mapping[str, Any], now: datetime,
) -> dict[str, Any]:
    """Areas without a lead, stalled areas with a lead, idle projects, and written pages waiting to land."""
    coord_ok = coord_meta.get("state") != "unknown"
    areas = list(areas_without_lead) if coord_ok else []
    stalled = list(stalled_areas) if coord_ok else []
    run_st, run_bound = running.get("state"), int(running.get("bound_s") or 180)
    if monitor.reason or run_st in {"unknown", "partial"}:
        proj_meta = _brief_src("projects", None if monitor.reason else running.get("observed_at"), run_bound, now, reason=monitor.reason or running.get("reason") or "running_incomplete")
        idle_projects, idle_total = [], None
    else:
        proj_meta = _brief_src("projects", running.get("observed_at"), run_bound, now, age_s=running.get("age_s"),
                               state="stale" if run_st == "stale" else None, reason=running.get("reason") if run_st == "stale" else None)
        raw_run_items = running.get("items")
        run_items: list[Any] = raw_run_items if isinstance(raw_run_items, list) else []
        active = {v.strip().lower() for it in run_items if isinstance(it, Mapping) and it.get("state") != "gone"
                  for f in ("project", "repository") if isinstance(v := it.get(f), str) and v.strip()}
        raw_repo_rows = repo_status.get("repositories")
        repo_rows: list[Any] = raw_repo_rows if isinstance(raw_repo_rows, list) else []
        active.update(v.strip().lower() for r in repo_rows if isinstance(r, Mapping) and (_count(r.get("live_workers")) or 0) > 0
                      for f in ("name", "key") if isinstance(v := r.get(f), str) and v.strip())
        raw_needs_items = needs.get("items")
        needs_items: list[Any] = raw_needs_items if isinstance(raw_needs_items, list) else []
        wait_repos = {rk.lower() for it in needs_items for ref in _map(_map(it).get("blocks")).get("public") or []
                      if isinstance(ref, Mapping) and isinstance(rk := ref.get("repo"), str) and rk}
        candidates, seen = [], set()
        for rk, proj in monitor.named.items():
            if proj.name.lower() not in seen:
                seen.add(proj.name.lower())
                candidates.append((rk, proj.key, proj.name))
        for r in repo_rows:
            if isinstance(r, Mapping) and r.get("private") is False and r.get("status") == "ok" and (rn := str(r.get("name") or "").strip()) and rn.lower() not in seen:
                seen.add(rn.lower())
                rk = str(r.get("key") or rn).strip()
                candidates.append((rk, monitor.named[rk].key if rk in monitor.named else None, rn))
        idle_projects = [
            {"name": lbl, "project_key": pkey, "reason": project_reasons.get(rk) or ("waiting for your answer" if rk.lower() in wait_repos else None),
             "url": f"/projects#project-{quote(pkey, safe='')}" if pkey else "/projects#projects"}
            for rk, pkey, lbl in candidates if lbl.lower() not in active and rk.lower() not in active
        ]
        idle_total = len(idle_projects)
    p_bound, stored_pages = int(readers.page_life_router.STALE_AFTER_SECONDS), _stored_pages_snapshot(ctx, readers, now)
    if stored_pages is not None and stored_pages[0].get("availability") == "ok":
        live_ov, live_pulls = _stored_page_live(ctx, readers)
        gh_src = _map(live_ov.get("github")) if isinstance(live_ov, Mapping) else {}
        act_src = _map(live_ov.get("activity")) if isinstance(live_ov, Mapping) else {}
        gh_state, act_state = gh_src.get("state"), act_src.get("state")
        if isinstance(live_ov, Mapping) and gh_state in ("ok", "late") and act_state in ("ok", "late"):
            wl_calc = waiting_written_pages(stored_pages[0], live_ov, open_prs_by_number, page_live_pulls=live_pulls)
            is_late = gh_state == "late" or act_state == "late"
            stamps = [st for st in (_stamp(gh_src.get("read_at")), _stamp(act_src.get("read_at")), _stamp(stored_pages[0].get("collected_at"))) if st]
            wl_meta = _brief_src("waiting_lessons", min(stamps) if stamps else None, p_bound, now,
                                 state="stale" if is_late else None, reason="page_live_stale" if is_late else None)
            waiting_lessons: dict[str, Any] = {**wl_meta, **wl_calc}
        else:
            is_warming = (gh_state == "reading" or act_state == "reading") and gh_state != "unreachable" and act_state != "unreachable"
            bad_state = gh_state if gh_state not in ("ok", "late") else act_state
            wl_reason = "page_live_reading" if is_warming else ("page_live_not_ready" if live_ov is None else f"page_live_{_token(bad_state) or 'unavailable'}")
            wl_meta = _brief_src("waiting_lessons", None, p_bound, now, reason=wl_reason)
            waiting_lessons = {**wl_meta, "warming": is_warming, "total": None, "by_kind": [], "oldest_at": None, "url": "/pages"}
    else:
        wl_meta = _brief_src("waiting_lessons", None, p_bound, now, reason="page_life_not_ready")
        waiting_lessons = {**wl_meta, "warming": False, "total": None, "by_kind": [], "oldest_at": None, "url": "/pages"}
    sources = {"areas": dict(coord_meta), "projects": proj_meta, "waiting_lessons": wl_meta}
    return {
        **_combine_brief(sources), "sources": sources,
        "areas_without_lead": areas[:_HOME_BRIEF_ITEMS_LIMIT], "areas_without_lead_total": len(areas) if coord_ok else None,
        "stalled_areas": stalled[:_HOME_BRIEF_ITEMS_LIMIT], "stalled_areas_total": len(stalled) if coord_ok else None,
        "idle_projects": idle_projects[:_HOME_BRIEF_ITEMS_LIMIT], "idle_projects_total": idle_total,
        "waiting_lessons": waiting_lessons,
    }


def _brief_failures(ctx: Any, readers: Any, now: datetime) -> dict[str, Any]:
    bound = int(TELEMETRY_FRESH_S)
    empty = {"failed_work": None, "recovered_work": None, "refused_starts": None, "reporting_faults": None, "log_complete": None, "url": "/telemetry"}
    if (ctx.roots.batch_state_dir / "telemetry" / "events").is_dir():
        def _read_24h() -> dict[str, Any]:
            from lu_machinery.telemetry import query as tq  # noqa: PLC0415 - server reader only

            obs = now.isoformat(timespec="seconds").replace("+00:00", "Z")
            try:
                body = tq.errors(tq.open_read(ctx.roots.batch_state_dir, tq.TRUSTED_CALLER), hours=24)
            except Exception:
                return {"status": "unknown", "reason": "telemetry_unavailable", "observed_at": obs}
            wh, den = _map(_map(body.get("result")).get("work_health")), _map(body.get("denominators"))
            if _count(den.get("events_read")) == 0 and den.get("log_complete") is not True:
                return {"status": "unknown", "reason": "telemetry_log_empty", "observed_at": obs}
            return {"status": "ok", "observed_at": obs, "failed_work": _count(wh.get("failed_work_total")),
                    "recovered_work": _count(wh.get("recovered_work_total")), "refused_starts": _count(wh.get("refused_tasks_total")),
                    "reporting_faults": _count(wh.get("unknown_outcomes_total")), "log_complete": den.get("log_complete") is True}

        data = readers.state_helpers.cache_get_or_compute(readers.state_helpers.ctx_scoped_ttl_key(ctx, "brief", "telemetry-24h"), _BRIEF_TELEMETRY_TTL_S, _read_24h)
        if data.get("status") != "ok":
            return {**_brief_src("telemetry", data.get("observed_at"), bound, now, reason=data.get("reason") or "telemetry_unavailable"), **empty, "window_hours": 24}
        return {**_brief_src("telemetry", data.get("observed_at"), bound, now), **{k: data[k] for k in ("failed_work", "recovered_work", "refused_starts", "reporting_faults", "log_complete")}, "window_hours": 24, "url": "/telemetry"}
    payload = readers.telemetry.stored_public_failures(ctx)
    wh = _map((payload or {}).get("work_health"))
    if payload is None or payload.get("status") != "ok" or _count(wh.get("failed_work_total")) is None:
        reason = "telemetry_pending" if payload is None else ("telemetry_unavailable" if payload.get("status") != "ok" else "telemetry_work_health_unavailable")
        return {**_brief_src("telemetry", (payload or {}).get("observed_at"), bound, now, reason=reason), **empty, "window_hours": 24}
    return {**_brief_src("telemetry", payload.get("observed_at"), bound, now), **empty,
            "failed_work": _count(wh.get("failed_work_total")), "recovered_work": _count(wh.get("recovered_work_total")),
            "refused_starts": _count(wh.get("refused_tasks_total")), "reporting_faults": _count(wh.get("unknown_outcomes_total")),
            "window_hours": _count(payload.get("window_hours")) or 24, "log_complete": payload.get("log_complete") is True}


def _brief_disk(ctx: Any, readers: Any, now: datetime) -> dict[str, Any]:
    bound = int(readers.ops.DISK_STALE_AFTER_S)
    stored = readers.state_helpers.cache_get_stored(readers.state_helpers.ctx_scoped_ttl_key(ctx, "ops", "disk"))
    if stored is None or not isinstance(stored[0], dict):
        return {**_brief_src("disk", None, bound, now, reason="disk_not_cached"), "problem": None, "summary": None, "url": "/machinery#disk"}
    data = stored[0]
    if data.get("status") != "ok":
        return {**_brief_src("disk", data.get("observed_at"), bound, now, reason=f"disk_{_token(data.get('reason_code')) or 'unknown'}"), "problem": True, "summary": "unavailable", "url": "/machinery#disk"}
    over = sum(1 for s in data.get("servers") or [] if isinstance(s, Mapping) for fs in s.get("filesystems") or [] if isinstance(fs, Mapping)
               for c in fs.get("categories") or [] if isinstance(c, Mapping) and isinstance(c.get("over_limit_bytes"), (int, float)) and c["over_limit_bytes"] > 0)
    inc = sum(1 for s in data.get("servers") or [] if isinstance(s, Mapping) for fs in s.get("filesystems") or [] if isinstance(fs, Mapping) and fs.get("complete") is not True)
    stale_srv = sum(1 for s in data.get("servers") or [] if isinstance(s, Mapping) and s.get("status") != "ok")
    unrep = _count(data.get("unreported_servers")) or 0
    parts = [*([f"{over} over limit"] if over else []), *([f"{inc} incomplete"] if inc else []),
             *([f"{stale_srv} stale/unknown"] if stale_srv else []), *([f"{unrep} unreported"] if unrep else [])]
    meta = _brief_src("disk", data.get("observed_at"), bound, now)
    return {**meta, "problem": bool(parts) or meta["state"] != "fresh", "summary": ", ".join(parts) if parts else "ok", "url": "/machinery#disk"}


def _brief_lead(needs: Mapping[str, Any], blocked: Mapping[str, Any], limits: Mapping[str, Any], delivered: Mapping[str, Any], machinery: Mapping[str, Any]) -> dict[str, Any]:
    fresh_blk = {k for k, s in _map(blocked.get("sources")).items() if s.get("state") == "fresh"}
    login = next((i for i in blocked.get("items") or [] if i.get("kind") == "sign_in"), None)
    if login is not None and login["source"] in fresh_blk:
        return {"kind": "sign_in", "headline": f"{login['title']}: {login['detail']}.", "reason": None, "target": login["url"]}
    if needs["state"] != "fresh":
        return {"kind": "unknown", "headline": "Owner waits could not be verified.", "reason": needs.get("reason"), "target": "#owner-waits"}
    if needs["total"]:
        return {"kind": "owner_wait", "headline": needs["items"][0]["what"], "reason": None, "target": "#owner-waits-list"}
    if (blk := next((i for i in blocked.get("items") or [] if i.get("source") in fresh_blk), None)) is not None:
        return {"kind": "blocked", "headline": f"Blocked: {blk['title']} ({blk['detail']})", "reason": None, "target": blk.get("url") or "/projects"}
    if limits["state"] in {"fresh", "partial"} and (first := next((i for i in limits.get("items") or [] if i.get("category") == "runs_out"), None)) is not None:
        return {"kind": "limit", "headline": f"Running out: {first['account']} ({first['kind_label']}) {'used up now' if first.get('exhausted') else 'runs out before reset'}", "reason": None, "target": "/subscriptions"}
    fresh_del = {k for k, s in _map(delivered.get("sources")).items() if s.get("state") in {"fresh", "partial"}}
    if (deliv := next((i for i in delivered.get("items") or [] if i.get("source") in fresh_del), None)) is not None:
        return {"kind": "delivered", "headline": f"Delivered: {deliv['project']} — {deliv['title']}", "reason": None, "target": deliv.get("url") or "/projects"}
    if delivered.get("state") in {"fresh", "partial"} and (priv := delivered.get("private_24h_total") or 0) > 0:
        return {"kind": "delivered", "headline": f"Delivered: {priv} private change{'s' if priv != 1 else ''} in the last 24h", "reason": None, "target": "/projects"}
    if blocked["state"] == "fresh" and limits["state"] == "fresh" and delivered["state"] == "fresh" and machinery.get("ok") is True:
        return {"kind": "quiet", "headline": "Nothing needs you.", "reason": None, "target": None}
    return {"kind": "unknown", "headline": "Nothing waiting on you; some readings are incomplete.", "reason": "incomplete_coverage", "target": "#brief-machinery"}


def build_brief(ctx: Any, *, now: datetime | None = None, request: Any = None) -> dict[str, Any]:
    """Daily Monitor brief from stored readings only: starts no collection, calls no HTTP route or provider."""
    now, readers = now or datetime.now(UTC), _readers()
    monitor, confirmed = readers.config.monitor_projects(), readers.prs.confirmed_public_by_key(ctx)

    def safe(name: str, fn: Callable[[], Any], fallback: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # one broken reader never hides the others
            reason = f"{name}_reader_failed:{type(exc).__name__}"[:64]
            return {**fallback, "source": name, "observed_at": None, "age_s": None, "state": "unknown", "reason": reason} if isinstance(fallback, dict) else fallback(reason)

    needs = safe("owner_waits", lambda: _brief_needs_answer(ctx, readers, monitor, confirmed, now),
                 {"bound_s": int(OWNER_WAITS_FRESH_S), "total": None, "items": [], "owner_waits": None})
    owner_orders = safe("owner_orders", lambda: _brief_owner_orders(ctx, readers, monitor, confirmed, now),
                        {"bound_s": int(OWNER_WAITS_FRESH_S), "total_unproven": None, "groups_total": None,
                         "overflow": None, "counts": None, "items": []})
    wait_whats = {i["what"] for i in needs.get("items") or [] if isinstance(i, Mapping) and isinstance(i.get("what"), str)}
    wait_refs: set[str] = set()
    for i in needs.get("items") or []:
        for r in _map(_map(i).get("blocks")).get("public") or []:
            if not isinstance(r, Mapping) or r.get("number") is None:
                continue
            repo_id, num = str(r.get("repo") or ""), r["number"]
            if repo_id:
                wait_refs.add(f"{repo_id}#{num}".lower())
                if slug := monitor.active_slugs.get(repo_id):
                    wait_refs.add(f"{slug}#{num}".lower())
            if isinstance(r.get("url"), str) and (m := re.match(r"^https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)$", r["url"])):
                wait_refs.add(f"{m.group(1)}#{m.group(2)}".lower())
    running = safe("task_store", lambda: _brief_running(ctx, readers, confirmed, now), {"bound_s": int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S), "total": None, "waiting": None, "items": []})
    ended = safe("task_store", lambda: _brief_ended(ctx, readers, confirmed, now, request), {"bound_s": int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S), **_NOTHING_ENDED})
    cloud = safe("cloud_agents", lambda: _brief_cloud(ctx, readers, confirmed, now), {"bound_s": int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S), "branches_age_s": None, "items": []})
    active_task_ids: set[str] = set()
    active_pr_urls: set[str] = set()
    for row in running.get("items") or []:
        if not isinstance(row, Mapping) or row.get("state") in ("gone", "waiting_gone"):
            continue
        if isinstance(tid := row.get("task_id"), str) and tid:
            active_task_ids.add(tid)
        for res in row.get("results") or []:
            if isinstance(res, Mapping) and res.get("kind") == "pull_request" and isinstance(u := res.get("url"), str):
                active_pr_urls.add(u)
    coord_meta, coord_items, coord_prob = safe("coordinators", lambda: _brief_coordinators(ctx, readers, now, request, wait_whats), lambda r: (_brief_src("coordinators", None, 60, now, reason=r), [], True))
    coord_areas_without_lead: list[dict[str, Any]] = list(coord_meta.pop("areas_without_lead", None) or [])
    coord_stalled_areas: list[dict[str, Any]] = list(coord_meta.pop("stalled_areas", None) or [])
    confirmed_keys = {k for k, _slug in confirmed}
    raw_project_reasons = coord_meta.pop("project_reasons", None)
    coord_project_reasons: dict[str, str] = {
        k: v for k, v in (raw_project_reasons.items() if isinstance(raw_project_reasons, Mapping) else ())
        if isinstance(k, str) and isinstance(v, str) and k in confirmed_keys
    }
    pr_meta, pr_items, pr_priv, repo_status, pr_unread = safe(
        "pull_requests",
        lambda: _brief_prs_and_repos(ctx, readers, monitor, now, wait_refs, frozenset(active_task_ids), frozenset(active_pr_urls), confirmed),
        lambda r: (_brief_src("pull_requests", None, 210, now, reason=r), [], 0, {"repositories": [], "unattributed_workers": None, "main_ci_problem": False}, []),
    )
    plan_meta, plan_items, plan_priv = safe("planning", lambda: _brief_planning_blockers(ctx, readers, monitor, now, wait_refs), lambda r: (_brief_src("planning", None, 420, now, reason=r), [], 0))
    login_meta, login_items = safe("sign_ins", lambda: _brief_sign_ins(readers, now), lambda r: (_brief_src("sign_ins", None, 1200, now, reason=r), []))
    blk_sources = {"coordinators": {**coord_meta, "problem": coord_prob}, "pull_requests": pr_meta, "planning": plan_meta, "sign_ins": login_meta}
    raw_blk = [*login_items, *coord_items, *plan_items, *pr_items]
    raw_blk.sort(key=lambda i: (i.get("_tier", 9), i.get("_weight", 0), i.get("_direct", 0), i.get("since") or ""))
    blk_items = [{k: v for k, v in item.items() if not k.startswith("_")} for item in raw_blk]
    pr_groups = {(i.get("project_name") or "", i.get("detail") or "cannot merge") for i in blk_items if i.get("kind") == "pull_request"}
    home_repair_counts = {
        "coordinators": sum(1 for i in blk_items if i.get("kind") == "coordinator"),
        "pull_requests": sum(1 for i in blk_items if i.get("kind") == "dependency_updates") + len(pr_groups),
    }
    blk_priv = pr_priv + plan_priv
    blk_total = sum(int(i.get("count", 1)) for i in blk_items) + blk_priv
    blocked = {**_combine_brief(blk_sources), "sources": blk_sources, "items": blk_items[:20],
               "home_repair_counts": home_repair_counts,
               "total": blk_total if any(s["state"] != "unknown" for s in blk_sources.values()) else None, "private_count": blk_priv, "more_url": "/projects"}
    subs_bundle: dict[str, Any] = {}

    def _load_subs() -> tuple[Mapping[str, Any], Mapping[str, Any] | None, Mapping[str, Mapping[str, Any]]]:
        if not subs_bundle:
            subs = readers.subscriptions
            snap = subs.subscriptions_snapshot(now=now)
            cfg = subs.pace_config_or_none()
            states = subs.with_announced_reset(
                subs.pool_statuses(snap, config=cfg, now=now, readings=subs.READINGS), snap,
                subs.announced_codex_reset(ctx.roots.batch_state_dir, now), config=cfg, now=now)
            subs_bundle.update(snapshot=snap, config=cfg, pool_states=states)
        return subs_bundle["snapshot"], subs_bundle["config"], subs_bundle["pool_states"]

    credits_bundle: tuple[list[dict[str, Any]], dict[str, Any], Mapping[str, Any]] | None = None

    def _load_credits() -> tuple[list[dict[str, Any]], dict[str, Any], Mapping[str, Any]]:
        nonlocal credits_bundle
        if credits_bundle is None:
            snap, cfg, _states = _load_subs()
            rows = {r["account"]: r for p in snap.get("providers") or [] for r in p.get("accounts") or [] if isinstance(r, dict) and isinstance(r.get("account"), str)}
            credits_bundle = _brief_credit_rows(ctx, readers, now, rows, cfg)
        return credits_bundle

    limits = safe("ai_accounts", lambda: _brief_running_out(ctx, readers, now, credit_bundle=_load_credits(), **dict(zip(("snapshot", "config", "pool_states"), _load_subs(), strict=True))),
                  {"bound_s": 900, "lead": None, "items": [], "total": None, "runs_out_count": 0, "unspent_count": 0, "fine_count": 0, "unknown_count": 0, "unmeasured_weekly_accounts": [], "unforecast_primary_count": 0, "unknown_items": [], "more_url": "/subscriptions"})
    pace = safe("pace", lambda: readers.state.build_pace_snapshot(now=now, ctx=ctx, in_flight_by_pool=_pool_worker_counts(ctx, readers), credit_pools=_brief_pace_credit_rows(ctx, readers, _load_credits()[0], _load_credits()[2]), **dict(zip(("snapshot", "config", "pool_states"), _load_subs(), strict=True))),
                {"schema_version": readers.state.PACE_SCHEMA_VERSION, "generated_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                 "bound_s": 900, "active_count": 0, "accounts": []})
    delivered = safe("milestones_history", lambda: _brief_delivered(ctx, readers, monitor, confirmed, now),
                     {"bound_s": 5400, "sources": {}, "total_24h": None, "private_24h_total": 0, "by_project": [], "unreadable_repositories": [], "items": [], "more_url": "/projects"})
    prompt_surprises = safe(
        "regular_prompts",
        lambda: _brief_prompt_surprises(ctx, readers, needs.get("owner_waits"), now),
        {"bound_s": int(_PROMPTS_FRESH_S), "total": None, "items": [], "more_url": "/prompts"},
    )
    unread_lessons, new_since_yesterday = safe(
        "page_history",
        lambda: _brief_page_history_and_new(ctx, readers, monitor, confirmed, now),
        lambda r: (
            {**_brief_src("page_history", None, int(readers.page_life_router.STALE_AFTER_SECONDS), now, reason=r), "total": None, "url": "/pages"},
            {**_brief_src("new_since_yesterday", None, int(readers.page_life_router.STALE_AFTER_SECONDS), now, reason=r),
             "sources": {}, "total": None, "pages_total": None, "journal_total": None, "items": [], "more_url": "/pages"},
        ),
    )
    open_prs_by_repo = repo_status.pop("_open_prs_by_repo", {}) if isinstance(repo_status, dict) else {}
    content_slug = (monitor.active_slugs.get("public") or "").strip().lower()
    content_open_prs = {
        num: pr for (slug, num), pr in open_prs_by_repo.items()
        if content_slug and slug == content_slug
    } if isinstance(open_prs_by_repo, Mapping) else {}
    stands_still = safe(
        "stands_still",
        lambda: _brief_stands_still(ctx, readers, coord_meta, coord_areas_without_lead, coord_stalled_areas, coord_project_reasons, running, repo_status, content_open_prs, monitor, needs, now),
        {
            "bound_s": int(readers.workers.WORKERS_SNAPSHOT_STALE_AFTER_S), "sources": {},
            "areas_without_lead": [], "areas_without_lead_total": None,
            "stalled_areas": [], "stalled_areas_total": None,
            "idle_projects": [], "idle_projects_total": None,
            "waiting_lessons": {"state": "unknown", "reason": "stands_still_reader_failed", "total": None, "by_kind": [], "oldest_at": None, "url": "/pages"},
        },
    )

    def _alerts() -> dict[str, Any]:
        raw, bound = readers.ops.stored_alerts(ctx), int(readers.ops.ALERTS_STALE_AFTER_S)
        if raw is None or raw.get("status") != "ok":
            return {**_brief_src("alerts", (raw or {}).get("observed_at"), bound, now, reason="alerts_pending" if raw is None else f"alerts_{_token(raw.get('reason_code')) or 'unknown'}"), "firing": None, "critical": 0, "heartbeat": None, "problem": True, "items": [], "url": "/machinery#alerts"}
        raw_probs = [a for a in raw.get("alerts") or [] if isinstance(a, Mapping) and a.get("severity") != "info"]
        present_names = {
            name for a in raw_probs
            if isinstance(name := a.get("alertname"), str) and name not in {"CtoCriticalIncident", "UnrecognizedAlert"}
        }
        present_titles = {
            title for a in raw_probs
            if a.get("alertname") != "CtoCriticalIncident"
            and isinstance(title := _clean_text(a.get("title"), readers), str)
        }
        probs = [
            a for a in raw_probs
            if not (
                a.get("alertname") == "CtoCriticalIncident"
                and isinstance(subj := _clean_text(a.get("subject"), readers), str)
                and (subj in present_names or subj in present_titles)
            )
        ]
        sev_rank = readers.ops._SEVERITY_RANK
        grouped: dict[str, dict[str, Any]] = {}
        for alert in probs:
            raw_name = alert.get("alertname")
            alertname = raw_name if isinstance(raw_name, str) and _ALERT.fullmatch(raw_name) else None
            title = _clean_text(alert.get("title"), readers) or "Unknown alert"
            key = alertname or title
            meaning = _clean_text(alert.get("meaning"), readers)
            owner = _clean_text(alert.get("owner"), readers)
            next_step = _clean_text(alert.get("next_step"), readers)
            subject = _clean_text(alert.get("subject"), readers)
            raw_sev = alert.get("severity")
            sev = raw_sev if isinstance(raw_sev, str) and raw_sev in sev_rank else "unknown"
            marks = () if alertname in {None, "UnrecognizedAlert"} else tuple(
                mark for mark in ("needs_owner", "down_for_owner", "own_check") if alert.get(mark) is True
            )
            starts_at = _stamp(alert.get("starts_at"))
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "alertname": alertname,
                    "severity": sev,
                    "title": title,
                    "meaning": meaning,
                    "owner": owner,
                    "next_step": next_step,
                    "subjects": [subject] if subject else [],
                    "count": 1,
                    "since": starts_at,
                }
                for mark in marks:
                    entry[mark] = True
                grouped[key] = entry
            else:
                entry["count"] += 1
                if sev_rank[sev] > sev_rank[entry["severity"]]:
                    entry["severity"] = sev
                if meaning and not entry["meaning"]:
                    entry["meaning"] = meaning
                for mark in marks:
                    entry[mark] = True
                if subject and subject not in entry["subjects"]:
                    entry["subjects"].append(subject)
                if starts_at and (entry["since"] is None or starts_at < entry["since"]):
                    entry["since"] = starts_at
        alert_items = sorted(grouped.values(), key=lambda x: (0 if x["severity"] == "critical" else 1, x["since"] or "", x["title"]))
        meta, hb = _brief_src("alerts", raw.get("observed_at"), bound, now), raw.get("heartbeat") is True
        public_site_measured = raw.get("public_site_measured") is True or any(a.get("alertname") == "PublicSiteDown" for a in probs)
        return {**meta, "firing": len(probs), "critical": sum(a.get("severity") == "critical" for a in probs), "heartbeat": hb, "public_site_measured": public_site_measured, "problem": bool(probs) or not hb or meta["state"] != "fresh", "items": alert_items, "url": "/machinery#alerts"}

    alerts = safe("alerts", _alerts, {"bound_s": 60, "firing": None, "critical": 0, "heartbeat": None, "problem": True, "items": [], "url": "/machinery#alerts"})
    failures = safe("telemetry", lambda: _brief_failures(ctx, readers, now), {"bound_s": int(TELEMETRY_FRESH_S), "failed_work": None, "refused_starts": None, "reporting_faults": None, "window_hours": 24, "log_complete": None, "url": "/telemetry"})
    disk = safe("disk", lambda: _brief_disk(ctx, readers, now), {"bound_s": 120, "problem": None, "summary": None, "url": "/machinery#disk"})
    history = _map(delivered.get("sources"))
    readings = [
        ("Running agents", running, "#brief-running"),
        ("Cloud agents", cloud, "#brief-cloud"),
        ("Finished tasks", ended, "#brief-ended"),
        ("Owner waits", needs, "#owner-waits"),
        ("Owner orders", owner_orders, "#brief-owner-orders"),
        ("Owners", coord_meta, "/fleet#owners"),
        ("Sign-ins", login_meta, "/subscriptions"),
        ("Pull requests", pr_meta, "/pull-requests"),
        ("Planning", plan_meta, "/projects"),
        ("Limits", limits, "/subscriptions"),
        ("Delivered history", history.get("milestones_history") or delivered, "/projects"),
        ("Journal", history.get("journal") or delivered, "/journal"),
        ("Alerts", alerts, "/machinery#alerts"),
        ("Telemetry", failures, "/telemetry"),
    ]
    if disk.get("reason") != "disk_not_cached":
        readings.append(("Disk", disk, "#disk"))
    if str(pace.get("reason")).startswith("pace_reader_failed:"):
        readings.append(("Pace", pace, "#brief-pace"))
    untrusted = [{"label": lbl, "source": src.get("source"), "state": src.get("state"), "reason": src.get("reason"), "url": url}
                 for lbl, src, url in readings if src.get("state") != "fresh"]
    untrusted.extend({"label": f"{r} repository", "source": "repository", "state": "unknown", "reason": "unreadable", "url": "/projects"}
                     for r in dict.fromkeys([*pr_unread, *(delivered.get("unreadable_repositories") or [])]))
    mach_sources = {"alerts": alerts, "telemetry": failures, **({"disk": disk} if disk.get("reason") != "disk_not_cached" else {})}
    mach_ok = (alerts.get("state") == "fresh" and alerts.get("firing") == 0 and alerts.get("heartbeat") is True
               and failures.get("state") == "fresh" and failures.get("failed_work") == 0 and (failures.get("reporting_faults") or 0) == 0
               and failures.get("log_complete") is True and disk.get("problem") is not True and not untrusted)
    machinery = {**_combine_brief(mach_sources), "ok": mach_ok, "alerts": alerts, "failures": failures, "disk": disk, "untrusted_readings": untrusted}
    return {"schema_version": BRIEF_SCHEMA, "generated_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "lead": _brief_lead(needs, blocked, limits, delivered, machinery), "projects": monitor.catalog(),
            "running": running, "cloud": cloud, "ended": ended, "needs_answer": needs, "owner_orders": owner_orders, "blocked": blocked, "running_out": limits, "pace": pace, "delivered": delivered,
            "prompt_surprises": prompt_surprises, "unread_lessons": unread_lessons,
            "new_since_yesterday": new_since_yesterday, "stands_still": stands_still,
            "machinery": machinery, "repo_status": {**pr_meta, **repo_status}}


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
        projected, runs_out = _count(warning.get("projected_left_pct")), _stamp(warning.get("runs_out_at"))
        reason = _token(warning.get("reason")) or "no_reading"
        if reason == "weekly_used_up":
            outlook = "used up"
        elif runs_out:
            outlook = f"used up {runs_out[:16]}Z"
        elif projected is not None and projected <= 100:
            outlook = f"{projected}% projected" if detail else f"{projected}%"
        else:
            outlook = f"no forecast: {reason}" if detail else f"? {reason}"
        hours, workers = _n(row.get("reset_hours")), _n(row.get("live_workers"))
        if detail:
            text = f"{row['pool']}={status}({outlook}, {hours}h to reset, workers={workers})"
        else:
            text = f"{row['pool']}={status}({outlook}/{hours}h/{workers})"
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
        if missing := _count(row.get("missing")):
            part += f" ({missing} missing, counts incomplete)"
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
        live = _count(row.get("live"))
        live_text = "=unknown" if live is None else f"{'>=' if unattributed else '='}{live}"
        worker_parts.append(f"{server} live{live_text}")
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
