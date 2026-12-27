"""Replay recorded dispatch routing choices against baseline and live rules (#3584).

Reads exported task choices (JSONL), account usage readings (JSONL) and optional start-queue
logs (text), then reports five metrics over the selected window:

1. Choices sent to an account measured ``too_fast`` while a sibling had room.
2. Allowance expired unused or ran out early per account (completed and open windows).
3. Minutes tasks waited on one server while the other server had room.
4. Tasks whose model and job did not fit ``job_routing.yaml``.
5. Tasks where a hand-set override (account pin, server pin, pace override, force admission)
   decided.

Runs strictly offline on supplied files: no network, no services, no paid runs. Output never
emits host names, account emails or host file paths.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import job_routing, placement, pool_pace
from lu_machinery.review.model_catalog import canonical_model_id, load_model_catalog

_MAX_JSON_DEPTH = 64  # not-a-parameter: bound for reading exported task records
_RESET_MATCH_S = 300.0  # not-a-parameter: match meter reset jitter up to 5 minutes
_DROP_PCT_NEW_WINDOW = 5.0  # not-a-parameter: drop in used_pct marking an early reset
_MAX_SNAP_AGE_S = pool_pace.MAX_BUDGET_AGE_S
_MAX_QUEUE_GAP_MIN = 5.0  # not-a-parameter: cap inter-attempt gap when summing queue waits
_DEFAULT_QUEUE_STEP_MIN = 0.5  # not-a-parameter: 30s retry cadence of the start queue
_GIB = 1024**3

_STARTQ_LINE_RE = re.compile(r"^(\d{2}) (\d{2}):(\d{2}) (\S+) (\d+) (.*)$")
_STARTQ_LOAD_RE = re.compile(
    r"load per CPU / free GB: main ([\d.]+)/(\d+), second ([\d.]+)/(\d+)"
)
_STARTQ_DISK_RE = re.compile(r"(main|second) disk at ([\d.]+)%")

# Labels mapped to subscription pool IDs when matching explicit pins to pool snapshots.
_AGENT_LABEL_TO_POOL: dict[tuple[str, str], str] = {
    ("claude", "a"): "claude:a",
    ("claude", "b"): "claude:b",
    ("codex", "sub"): "codex:a",
    ("codex", "a-sub"): "codex:a",
    ("codex", "b-sub"): "codex:b",
    ("agy", "a"): "agy:gemini",
    ("agy", "b"): "agy:gemini:b",
}
_POOL_TO_AGENT_LABEL: dict[str, tuple[str, str]] = {
    "claude:a": ("claude", "a"),
    "claude:b": ("claude", "b"),
    "codex:a": ("codex", "sub"),
    "codex:b": ("codex", "b-sub"),
    "agy:gemini": ("agy", "a"),
    "agy:gemini:b": ("agy", "b"),
}

AccountChooser = Callable[
    [str, str, Mapping[str, Any] | None, Callable[[str], str | None], datetime, bool],
    dict[str, Any],
]


@dataclass(frozen=True)
class QueueEvent:
    """One parsed line from a start-queue log."""

    at: datetime
    task_id: str
    returncode: int
    text: str
    main_load: float | None
    main_free_gb: int | None
    peer_load: float | None
    peer_free_gb: int | None
    disk_server: str | None = None
    disk_pct: float | None = None


def _parse_iso(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _num(value: object) -> float | None:
    return pool_pace._number(value)


def load_choices(
    path: Path, *, window_hours: float | None = 96.0,
) -> tuple[list[dict[str, Any]], datetime | None, datetime | None, int]:
    """Read exported choice records and filter to the trailing ``window_hours``."""
    all_rows: list[tuple[datetime | None, dict[str, Any]]] = []
    with path.open(encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            item = json_depth.loads(line, max_depth=_MAX_JSON_DEPTH)
            if isinstance(item, dict):
                all_rows.append((_parse_iso(item.get("started_at")), item))
    dated = [ts for ts, _ in all_rows if ts is not None]
    if not dated:
        return [row for _, row in all_rows], None, None, len(all_rows)
    window_end = max(dated)
    if window_hours is None:
        window_start = min(dated)
        filtered = [row for _, row in all_rows]
    else:
        window_start = window_end - timedelta(hours=window_hours)
        filtered = [row for ts, row in all_rows if ts is not None and ts >= window_start]
    filtered.sort(key=lambda r: str(r.get("started_at") or ""))
    return filtered, window_start, window_end, len(all_rows)


def load_usage_history(path: Path | None) -> list[tuple[datetime, str, float, datetime | None]]:
    """Read ``usage-history.jsonl`` rows of ``[timestamp, pool, used_pct, resets_at]``."""
    if path is None or not path.exists():
        return []
    out: list[tuple[datetime, str, float, datetime | None]] = []
    with path.open(encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            row = json_depth.loads(line, max_depth=_MAX_JSON_DEPTH)
            if not isinstance(row, list) or len(row) < 3:
                continue
            ts = _parse_iso(row[0])
            used = _num(row[2])
            reset = _parse_iso(row[3]) if len(row) > 3 else None
            if ts is not None and isinstance(row[1], str) and used is not None:
                out.append((ts, row[1], used, reset))
    out.sort(key=lambda item: item[0])
    return out


def load_start_queue_log(
    path: Path | None, *, reference: datetime | None = None,
) -> list[QueueEvent]:
    """Parse ``DD HH:MM task_id returncode rest`` lines from a start-queue log."""
    if path is None or not path.exists():
        return []
    ref = (reference or datetime.now(UTC)).astimezone(UTC)
    events: list[QueueEvent] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            m = _STARTQ_LINE_RE.match(raw.rstrip("\n"))
            if not m:
                continue
            day, hour, minute, task_id, code_s, text = m.groups()
            day_i = int(day)
            # Handle month rollover if log day is ahead of reference day.
            year, month = ref.year, ref.month
            if day_i > ref.day + 1:
                month -= 1
                if month == 0:
                    month, year = 12, year - 1
            try:
                at = datetime(year, month, day_i, int(hour), int(minute), tzinfo=UTC)
            except ValueError:
                continue
            lm = _STARTQ_LOAD_RE.search(text)
            ml = float(lm.group(1)) if lm else None
            mf = int(lm.group(2)) if lm else None
            pl = float(lm.group(3)) if lm else None
            pf = int(lm.group(4)) if lm else None
            dm = _STARTQ_DISK_RE.search(text)
            disk_srv = dm.group(1) if dm else None
            disk_pct = float(dm.group(2)) if dm else None
            events.append(QueueEvent(at, task_id, int(code_s), text, ml, mf, pl, pf, disk_srv, disk_pct))
    return events


def _snapshot_from_candidates(
    agent: str, candidates: Mapping[str, Any], generated_at: str,
) -> dict[str, Any]:
    pools: dict[str, dict[str, Any]] = {}
    credit_pools: dict[str, dict[str, Any]] = {}
    for label, cand in candidates.items():
        if not isinstance(cand, Mapping):
            continue
        raw_pools = cand.get("pools")
        if not isinstance(raw_pools, Mapping):
            continue
        for pid, pdata in raw_pools.items():
            if not isinstance(pid, str) or not isinstance(pdata, Mapping):
                continue
            row = dict(pdata)
            kind = row.pop("kind", "subscription")
            row["route"] = {"agent": agent, "account": label}
            if kind == "credit":
                row.setdefault("use", "dispatch")
                credit_pools[pid] = row
            else:
                if "window_started_at" not in row:
                    reset_dt = _parse_iso(row.get("weekly_resets_at") or row.get("resets_at"))
                    if reset_dt is not None:
                        row["window_started_at"] = (reset_dt - timedelta(hours=168)).isoformat()
                pools[pid] = row
    budget: dict[str, Any] = {"generated_at": generated_at, "pools": pools}
    if credit_pools:
        budget["credit_pools"] = credit_pools
    return budget


def _candidate_states(
    agent: str,
    candidates: Mapping[str, Any],
    now: datetime,
    *,
    is_review: bool,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Compute uniform verdict, room, deficit, and eligibility per account label."""
    budget = _snapshot_from_candidates(agent, candidates, now.isoformat())
    verdicts = pool_pace.pool_verdicts(budget["pools"], now)
    fallbacks = pool_pace.fallback_siblings(budget["pools"], now)
    states: dict[str, dict[str, Any]] = {}
    for label, cand in candidates.items():
        if not isinstance(cand, Mapping):
            continue
        raw_pools = cand.get("pools")
        if not isinstance(raw_pools, Mapping):
            continue
        sub_entries = [
            (pid, pdata)
            for pid, pdata in raw_pools.items()
            if isinstance(pdata, Mapping) and pdata.get("kind", "subscription") == "subscription"
        ]
        if not sub_entries:
            continue
        pid, prow = sub_entries[0]
        v_info = verdicts.get(pid) or {}
        used = _num(prow.get("used_pct"))
        room = max(0.0, 100.0 - used) if used is not None else None
        has_fb = bool(prow.get("has_fallback")) if isinstance(prow.get("has_fallback"), bool) else fallbacks.get(pid, False)
        even = pool_pace.line({**prow, "has_fallback": has_fb}, now, has_fallback=has_fb)
        starts_at = cand.get("starts_at") if "starts_at" in cand else even.get("starts_at")
        excluded = cand.get("excluded")
        reserved = (not is_review) and (
            cand.get("reserved_for_reviews") is True or pool_pace.is_review_reserved(pid, prow)
        )
        states[label] = {
            "pool": pid,
            "verdict": v_info.get("verdict") or cand.get("verdict") or "unknown",
            "room": room,
            "used_pct": used,
            "deficit": _num(cand.get("deficit_pct_per_hour")) if cand.get("deficit_pct_per_hour") is not None else _num(prow.get("pace_deficit_pct_per_hour")),
            "reset": _parse_iso(prow.get("weekly_resets_at") or prow.get("resets_at")),
            "excluded": excluded,
            "reserved": reserved,
            "ahead_of_line": (not is_review) and (starts_at is not None),
            "starts_at": starts_at,
        }
    return states, budget


def _is_too_fast_while_sibling_has_room(
    chosen: str | None, states: Mapping[str, Mapping[str, Any]],
) -> tuple[bool, list[str]]:
    """True when ``chosen`` is ``too_fast`` and another usable sibling is ``ok``/``too_slow`` with >5% room."""
    if not chosen or chosen not in states:
        return False, []
    if states[chosen]["verdict"] != "too_fast":
        return False, []
    relievers = [
        lbl for lbl, st in sorted(states.items())
        if lbl != chosen
        and st["excluded"] is None
        and not st["reserved"]
        and not st["ahead_of_line"]
        and st["verdict"] in ("ok", "too_slow")
        and (st["room"] is None or st["room"] > pool_pace.TARGET_LEFT_PCT)
    ]
    return bool(relievers), relievers


def _is_both_too_fast_picked_worse(
    chosen: str | None, states: Mapping[str, Mapping[str, Any]],
) -> bool:
    """True when all usable non-reserved siblings are ``too_fast`` and a sibling had a strictly better deficit."""
    if not chosen or chosen not in states:
        return False
    usable = [
        (lbl, st) for lbl, st in states.items()
        if st["excluded"] is None and not st["reserved"]
    ]
    if len(usable) < 2 or not all(st["verdict"] == "too_fast" for _, st in usable):
        return False
    c_def = states[chosen]["deficit"]
    if c_def is None:
        return False
    return any(
        lbl != chosen and st["deficit"] is not None and st["deficit"] > c_def + 0.05
        for lbl, st in usable
    )


def _default_account_chooser(
    agent: str,
    default: str,
    budget: Mapping[str, Any] | None,
    refusal: Callable[[str], str | None],
    now: datetime,
    for_review: bool,
) -> dict[str, Any]:
    return pool_pace.choose(agent, default, budget, refusal, now=now, for_review=for_review)


def _normalize_label(agent: str, label: str | None) -> str | None:
    if label is None:
        return None
    if agent == "codex" and label == "a-sub":
        return "sub"
    return label


def replay_accounts(
    rows: Sequence[Mapping[str, Any]],
    *,
    rule: str = "recorded",
    account_chooser: AccountChooser | None = None,
) -> dict[str, Any]:
    """Replay account decisions across unpinned (with candidates) and snapshot-matched explicit tasks."""
    chooser = account_chooser or _default_account_chooser

    # Index fresh snapshots per agent from embedded candidates so explicit pins can be evaluated too.
    snaps_by_agent: dict[str, list[tuple[float, datetime, Mapping[str, Any]]]] = defaultdict(list)
    for r in rows:
        ac = r.get("account_choice")
        if isinstance(ac, Mapping) and isinstance(ac.get("candidates"), Mapping) and ac["candidates"]:
            ag = ac.get("agent")
            idx_dt = _parse_iso(ac.get("budget_generated_at")) or _parse_iso(r.get("started_at"))
            if isinstance(ag, str) and idx_dt is not None:
                snaps_by_agent[ag].append((idx_dt.timestamp(), idx_dt, ac["candidates"]))
    snap_times: dict[str, list[float]] = {}
    for ag, items in snaps_by_agent.items():
        items.sort(key=lambda x: x[0])
        snap_times[ag] = [x[0] for x in items]

    unpinned_total = 0
    unpinned_too_fast = 0
    unpinned_by_agent: Counter[str] = Counter()
    unpinned_both_fast_worse = 0
    explicit_matched = 0
    explicit_too_fast = 0
    explicit_by_agent: Counter[str] = Counter()
    flips: list[dict[str, Any]] = []
    incidents: list[dict[str, Any]] = []

    for r in rows:
        ac = r.get("account_choice")
        if not isinstance(ac, Mapping):
            continue
        agent = ac.get("agent")
        if not isinstance(agent, str):
            continue
        is_review = bool(r.get("review_profile"))
        source = ac.get("source")
        recorded_chosen = _normalize_label(agent, str(ac.get("chosen")) if ac.get("chosen") is not None else None)
        started_dt = _parse_iso(r.get("started_at"))

        cands = ac.get("candidates") if isinstance(ac.get("candidates"), Mapping) and ac.get("candidates") else None
        snap_dt: datetime | None = None
        is_unpinned = cands is not None

        if is_unpinned:
            snap_dt = _parse_iso(ac.get("budget_generated_at")) or started_dt
            if snap_dt is None:
                continue
            unpinned_total += 1
        elif source == "explicit" and started_dt is not None and agent in snaps_by_agent:
            ts = started_dt.timestamp()
            times = snap_times[agent]
            idx = bisect_right(times, ts) - 1
            chosen_idx: int | None = None
            if idx >= 0 and ts - times[idx] <= _MAX_SNAP_AGE_S:
                chosen_idx = idx
            elif idx + 1 < len(times) and times[idx + 1] - ts <= 300.0:
                chosen_idx = idx + 1
            if chosen_idx is None:
                continue
            _, snap_dt, cands = snaps_by_agent[agent][chosen_idx]
            explicit_matched += 1
        else:
            continue

        if cands is None or snap_dt is None:
            continue
        states, budget = _candidate_states(agent, cands, snap_dt, is_review=is_review)

        if rule == "live":
            default = str(ac.get("default") or ("sub" if agent == "codex" else "a"))

            def refusal(label: str, _cands: Mapping[str, Any] = cands) -> str | None:
                ex = (_cands.get(label) or {}).get("excluded") if isinstance(_cands.get(label), Mapping) else None
                if isinstance(ex, str) and ex.startswith("refused: "):
                    return ex.removeprefix("refused: ")
                return None

            replayed = chooser(agent, default, budget, refusal, snap_dt, is_review)
            evaluated_chosen = _normalize_label(agent, str(replayed.get("chosen")) if replayed.get("chosen") else None)
        else:
            evaluated_chosen = recorded_chosen

        if recorded_chosen and evaluated_chosen and recorded_chosen != evaluated_chosen:
            from_pool = (states.get(recorded_chosen) or {}).get("pool") or _AGENT_LABEL_TO_POOL.get((agent, recorded_chosen))
            to_pool = (states.get(evaluated_chosen) or {}).get("pool") or _AGENT_LABEL_TO_POOL.get((agent, evaluated_chosen))
            if from_pool and to_pool and from_pool != to_pool and started_dt is not None:
                flips.append({
                    "at": started_dt.isoformat(),
                    "agent": agent,
                    "from_pool": from_pool,
                    "to_pool": to_pool,
                    "unpinned": is_unpinned,
                })

        bad, relievers = _is_too_fast_while_sibling_has_room(evaluated_chosen, states)
        if bad:
            if is_unpinned:
                unpinned_too_fast += 1
                unpinned_by_agent[agent] += 1
            else:
                explicit_too_fast += 1
                explicit_by_agent[agent] += 1
            incidents.append({
                "at": str(r.get("started_at") or ""),
                "task_id": str(r.get("task_id") or ""),
                "agent": agent,
                "chosen": evaluated_chosen,
                "chosen_pool": (states.get(evaluated_chosen or "") or {}).get("pool"),
                "chosen_room": (states.get(evaluated_chosen or "") or {}).get("room"),
                "chosen_deficit": (states.get(evaluated_chosen or "") or {}).get("deficit"),
                "relievers": [
                    {
                        "label": rl,
                        "pool": states[rl]["pool"],
                        "verdict": states[rl]["verdict"],
                        "room": states[rl]["room"],
                        "deficit": states[rl]["deficit"],
                    }
                    for rl in relievers
                ],
                "unpinned": is_unpinned,
            })
        elif is_unpinned and _is_both_too_fast_picked_worse(evaluated_chosen, states):
            unpinned_both_fast_worse += 1

    return {
        "rule": rule,
        "unpinned_total": unpinned_total,
        "unpinned_too_fast_while_sibling_has_room": unpinned_too_fast,
        "unpinned_too_fast_by_agent": dict(sorted(unpinned_by_agent.items())),
        "unpinned_both_too_fast_picked_worse": unpinned_both_fast_worse,
        "explicit_matched_to_snapshot": explicit_matched,
        "explicit_too_fast_while_sibling_has_room": explicit_too_fast,
        "explicit_too_fast_by_agent": dict(sorted(explicit_by_agent.items())),
        "total_too_fast_while_sibling_has_room": unpinned_too_fast + explicit_too_fast,
        "flips_count": len(flips),
        "flips": flips,
        "incidents": incidents,
    }


def _task_pool(row: Mapping[str, Any]) -> str | None:
    js = row.get("job_shadow")
    if isinstance(js, Mapping):
        actual_pool = js.get("actual_pool")
        if isinstance(actual_pool, str):
            return actual_pool
    ac = row.get("account_choice")
    if isinstance(ac, Mapping):
        ag, ch = ac.get("agent"), ac.get("chosen")
        if isinstance(ag, str) and isinstance(ch, str):
            return _AGENT_LABEL_TO_POOL.get((ag, ch))
    return None


def measure_allowances(
    rows: Sequence[Mapping[str, Any]],
    usage_rows: Sequence[tuple[datetime, str, float, datetime | None]],
    *,
    flips: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Segment pool usage into weekly windows and measure expired / early-runout allowance."""
    observations: dict[str, list[tuple[datetime, float, datetime | None, Mapping[str, Any] | None]]] = defaultdict(list)

    for r in rows:
        ac = r.get("account_choice")
        if not (isinstance(ac, Mapping) and isinstance(ac.get("candidates"), Mapping)):
            continue
        snap_dt = _parse_iso(ac.get("budget_generated_at")) or _parse_iso(r.get("started_at"))
        if snap_dt is None:
            continue
        for cand in ac["candidates"].values():
            if not isinstance(cand, Mapping):
                continue
            for pid, pdata in (cand.get("pools") or {}).items():
                if not isinstance(pid, str) or not isinstance(pdata, Mapping):
                    continue
                if pdata.get("kind", "subscription") != "subscription":
                    continue
                used = _num(pdata.get("used_pct"))
                if used is None:
                    continue
                reset = _parse_iso(pdata.get("weekly_resets_at") or pdata.get("resets_at"))
                observations[pid].append((snap_dt, used, reset, pdata))

    for ts, pid, used, reset in usage_rows:
        observations[pid].append((ts, used, reset, None))

    # Count actual task starts per pool by timestamp to estimate per-task burn when simulating flips.
    starts_by_pool: dict[str, list[datetime]] = defaultdict(list)
    for r in rows:
        pid = _task_pool(r)
        start_ts = _parse_iso(r.get("started_at"))
        if pid and start_ts is not None:
            starts_by_pool[pid].append(start_ts)

    flip_deltas: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for fl in flips or ():
        flip_ts = _parse_iso(fl.get("at"))
        if flip_ts is None:
            continue
        fp, tp = fl.get("from_pool"), fl.get("to_pool")
        if isinstance(fp, str):
            flip_deltas[fp].append((flip_ts, -1))
        if isinstance(tp, str):
            flip_deltas[tp].append((flip_ts, +1))

    accounts: dict[str, list[dict[str, Any]]] = {}
    for pid, pts in sorted(observations.items()):
        pts.sort(key=lambda item: item[0])
        dedup: list[tuple[datetime, float, datetime | None, Mapping[str, Any] | None]] = []
        for item in pts:
            if dedup and dedup[-1][0] == item[0]:
                # Prefer the richer record with pool metadata.
                if dedup[-1][3] is None and item[3] is not None:
                    dedup[-1] = item
                continue
            dedup.append(item)

        # Segment into windows (reset shifts > 5 min or used drops > 5 points).
        windows: list[list[tuple[datetime, float, datetime | None, Mapping[str, Any] | None]]] = []
        cur: list[tuple[datetime, float, datetime | None, Mapping[str, Any] | None]] = []
        for item in dedup:
            if cur:
                prev = cur[-1]
                reset_shifted = (
                    item[2] is not None and prev[2] is not None
                    and abs((item[2] - prev[2]).total_seconds()) > _RESET_MATCH_S
                )
                used_dropped = item[1] < prev[1] - _DROP_PCT_NEW_WINDOW
                if reset_shifted or used_dropped:
                    windows.append(cur)
                    cur = [item]
                    continue
            cur.append(item)
        if cur:
            windows.append(cur)

        win_summaries: list[dict[str, Any]] = []
        for idx, win in enumerate(windows):
            first_ts, first_used, _, _ = win[0]
            last_ts, last_used, last_reset, _ = win[-1]
            max_used = max(p[1] for p in win)
            next_win = windows[idx + 1] if idx + 1 < len(windows) else None
            next_start_ts = next_win[0][0] if next_win is not None else None
            next_reset = next_win[0][2] if next_win is not None else None
            same_anchor_mid_window = (
                next_win is not None
                and last_reset is not None
                and next_reset is not None
                and abs((next_reset - last_reset).total_seconds()) <= _RESET_MATCH_S
                and next_start_ts is not None
                and (last_reset - next_start_ts).total_seconds() > 3600.0
            )
            completed = (
                (next_start_ts is not None and not same_anchor_mid_window)
                or (last_reset is not None and last_ts >= last_reset)
            )

            hit99 = next((p[0] for p in win if p[1] >= pool_pace.EXHAUSTED_USED_PCT), None)
            expired_pct: float | None = None
            ran_out_early_h: float | None = None
            win_status = "mid_window_reset" if same_anchor_mid_window else ("completed" if completed else "open")
            verdict_name = win_status if win_status != "open" else "unknown"

            if same_anchor_mid_window:
                expired_pct = None
                ran_out_early_h = 0.0 if hit99 is None else round(max(0.0, (last_reset - hit99).total_seconds() / 3600.0), 2) if last_reset else None
            elif completed:
                end_ts = next_start_ts or last_reset or last_ts
                if last_reset is not None and next_start_ts is not None:
                    end_ts = min(last_reset, next_start_ts)
                if hit99 is not None:
                    expired_pct = 0.0
                    ran_out_early_h = round(max(0.0, (end_ts - hit99).total_seconds() / 3600.0), 2)
                else:
                    expired_pct = round(max(0.0, 100.0 - max_used), 1)
                    ran_out_early_h = 0.0
            else:
                # Open window: project outcome from the last rich snapshot via pool_pace.account_verdict.
                rich = next((p for p in reversed(win) if p[3] is not None), None)
                if rich is not None and rich[3] is not None:
                    v = pool_pace.account_verdict(rich[3], rich[0], pool=pid)
                    verdict_name = str(v.get("verdict") or "unknown")
                    if v.get("projected_expire_pct") is not None:
                        expired_pct = round(float(v["projected_expire_pct"]), 1)
                    if v.get("runs_out_before_reset_s") is not None:
                        ran_out_early_h = round(float(v["runs_out_before_reset_s"]) / 3600.0, 2)
                    elif verdict_name in ("ok", "too_slow"):
                        ran_out_early_h = 0.0

            summary: dict[str, Any] = {
                "window_index": idx,
                "status": win_status,
                "verdict": verdict_name,
                "first_at": first_ts.isoformat(),
                "last_at": last_ts.isoformat(),
                "resets_at": last_reset.isoformat() if last_reset else None,
                "used_start_pct": round(first_used, 1),
                "used_end_pct": round(last_used, 1),
                "max_used_pct": round(max_used, 1),
                "expired_pct": expired_pct,
                "ran_out_early_hours": ran_out_early_h,
            }

            if flips is not None:
                # Estimate simulated transfer for flipped dispatches within this window.
                win_end_bound = next_start_ts or (last_ts + timedelta(minutes=15))
                tasks_in_win = sum(1 for t in starts_by_pool.get(pid, ()) if first_ts <= t <= win_end_bound)
                net_flips = sum(d for t, d in flip_deltas.get(pid, ()) if first_ts <= t <= win_end_bound)
                used_gain = max(0.0, max_used - first_used)
                pp_per_task = min(2.0, used_gain / tasks_in_win) if tasks_in_win > 0 and used_gain > 0 else 0.0
                delta_pct = round(net_flips * pp_per_task, 1)
                sim_used = max(0.0, min(100.0, last_used + delta_pct))
                summary["simulated_flip_tasks"] = net_flips
                summary["simulated_delta_pct"] = delta_pct
                summary["simulated_used_pct"] = round(sim_used, 1)
                if expired_pct is not None:
                    summary["simulated_expired_pct"] = round(max(0.0, min(100.0, expired_pct - delta_pct)), 1)

            win_summaries.append(summary)
        accounts[pid] = win_summaries
    return {"accounts": accounts}


def replay_servers(
    rows: Sequence[Mapping[str, Any]],
    queue_events: Sequence[QueueEvent],
    *,
    rule: str = "recorded",
    max_load_per_cpu: float = 1.5,
    min_free_gb: int = 6,
) -> dict[str, Any]:
    """Measure server waits while the other server had room, and replay placement rules."""
    by_task: dict[str, list[QueueEvent]] = defaultdict(list)
    for ev in queue_events:
        by_task[ev.task_id].append(ev)

    total_server_hold_min = 0.0
    other_room_wait_min = 0.0
    avoidable_wait_min = 0.0
    main_only_repo_wait_min = 0.0
    task_waits: list[dict[str, Any]] = []

    live_settings = placement.PlacementSettings(enabled=True)
    task_class = placement.ClassReserve("codex:workspace-write", 1 * _GIB)
    floor_bytes = min_free_gb * _GIB

    for task_id, evs in by_task.items():
        evs.sort(key=lambda e: e.at)
        t_hold_min = 0.0
        t_other_min = 0.0
        t_avoidable_min = 0.0
        t_repo_only = False
        hold_reason = ""
        for i, ev in enumerate(evs):
            if ev.returncode != 3:
                continue
            low = ev.text.lower()
            is_main_hold = any(
                tok in low for tok in ("main load", "main disk", "main is full", "main memory")
            )
            is_peer_hold = any(
                tok in low for tok in ("second load", "second disk", "second memory")
            )
            if not (is_main_hold or is_peer_hold):
                continue
            is_repo_only = "infrastructure repository exists only on the main server" in low
            if is_repo_only:
                t_repo_only = True
            if not hold_reason:
                hold_reason = (
                    "main disk full" if "main disk" in low
                    else "main load above aim" if ("main load" in low or "main is full" in low)
                    else "main memory low" if "main memory" in low
                    else "second server limit"
                )
            if i + 1 < len(evs):
                dt_min = min(_MAX_QUEUE_GAP_MIN, max(_DEFAULT_QUEUE_STEP_MIN, (evs[i + 1].at - ev.at).total_seconds() / 60.0))
            else:
                dt_min = _DEFAULT_QUEUE_STEP_MIN

            peer_has_room = (
                ev.peer_load is not None and ev.peer_free_gb is not None
                and ev.peer_load <= max_load_per_cpu and ev.peer_free_gb >= min_free_gb
            )
            main_has_room = (
                ev.main_load is not None and ev.main_free_gb is not None
                and ev.main_load <= max_load_per_cpu and ev.main_free_gb >= min_free_gb
                and not (ev.disk_server == "main" and (ev.disk_pct or 0.0) >= 90.0)
            )
            other_has_room = (is_main_hold and peer_has_room) or (is_peer_hold and main_has_room)

            if rule == "live" and not is_repo_only and ev.main_load is not None and ev.peer_load is not None:
                # Replay through placement.place() with snapshots built from logged server room.
                now_mono = 1000.0
                snaps = {
                    placement.MAIN: placement.Snapshot(
                        placement.MAIN, now_mono, True,
                        (ev.main_free_gb or 0) * _GIB,
                        classes=frozenset({task_class.name}),
                        memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=1.0,
                        load_per_cpu=ev.main_load,
                    ),
                    "host-peer": placement.Snapshot(
                        "host-peer", now_mono, True,
                        (ev.peer_free_gb or 0) * _GIB,
                        classes=frozenset({task_class.name}),
                        memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=1.0,
                        load_per_cpu=ev.peer_load,
                    ),
                }
                def _get_snaps(
                    _s: Mapping[str, placement.Snapshot | None] = snaps,
                ) -> Mapping[str, placement.Snapshot | None]:
                    return _s

                dec = placement.place(
                    live_settings,
                    task_class=task_class,
                    snapshots=_get_snaps,
                    quarantined=lambda _n: False,
                    now=now_mono,
                    min_mem_available_bytes=floor_bytes,
                    max_load_per_cpu=max_load_per_cpu,
                )
                # If placement picks a server that actually has room, this task would NOT wait!
                picked_has_room = (dec.server == "host-peer" and peer_has_room) or (dec.server == placement.MAIN and main_has_room)
                if picked_has_room:
                    continue

            t_hold_min += dt_min
            if other_has_room:
                t_other_min += dt_min
                if not is_repo_only:
                    t_avoidable_min += dt_min

        if t_hold_min > 0:
            total_server_hold_min += t_hold_min
            other_room_wait_min += t_other_min
            avoidable_wait_min += t_avoidable_min
            if t_repo_only:
                main_only_repo_wait_min += t_other_min
            task_waits.append({
                "task_id": task_id,
                "wait_min_other_room": round(t_other_min, 1),
                "wait_min_total": round(t_hold_min, 1),
                "avoidable": not t_repo_only,
                "reason": hold_reason,
                "first_at": evs[0].at.isoformat(),
                "last_at": evs[-1].at.isoformat(),
            })

    task_waits.sort(key=lambda w: (-w["wait_min_other_room"], -w["wait_min_total"], w["task_id"]))

    # Summarize recorded placement outcomes from choices-96h.jsonl.
    by_server: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    peer_load_refusals = 0
    main_load_defers = 0
    peer_picked_while_overloaded = 0
    for r in rows:
        pl = r.get("placement")
        if isinstance(pl, Mapping):
            by_server[str(pl.get("server") or "unknown")] += 1
            by_reason[str(pl.get("reason") or "unknown")] += 1
            refused = pl.get("refused")
            if isinstance(refused, Mapping) and refused.get("host-peer") == "load_above_aim":
                peer_load_refusals += 1
            if pl.get("server") == "host-peer" and isinstance(pl.get("load_per_cpu"), (int, float)):
                limit = _num(pl.get("max_load_per_cpu")) or max_load_per_cpu
                if float(pl["load_per_cpu"]) > limit:
                    peer_picked_while_overloaded += 1
        err = str(r.get("error") or "")
        if "load_defer" in err:
            main_load_defers += 1

    return {
        "rule": rule,
        "total_server_hold_minutes": round(total_server_hold_min, 1),
        "waited_while_other_server_had_room_minutes": round(other_room_wait_min, 1),
        "avoidable_wait_minutes": round(avoidable_wait_min, 1),
        "main_only_repo_wait_minutes": round(main_only_repo_wait_min, 1),
        "tasks_waited_other_room": sum(1 for w in task_waits if w["wait_min_other_room"] > 0),
        "placement_by_server": dict(sorted(by_server.items())),
        "placement_by_reason": dict(by_reason.most_common(10)),
        "peer_load_above_aim_refusals": peer_load_refusals,
        "main_load_defer_errors": main_load_defers,
        "peer_picked_above_load_aim": peer_picked_while_overloaded,
        "top_waits": task_waits[:15],
    }


def _reconstruct_shadow_budget(js: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
    """Build a minimal routing-budget dict from ``job_shadow.candidates`` for live replay."""
    cands = js.get("candidates")
    if not isinstance(cands, Mapping) or not cands:
        return None
    pools: dict[str, dict[str, Any]] = {}
    for cand in cands.values():
        if not isinstance(cand, Mapping):
            continue
        raw_pools = cand.get("pools")
        if not isinstance(raw_pools, Mapping):
            continue
        for pid, pinfo in raw_pools.items():
            if not isinstance(pid, str) or not isinstance(pinfo, Mapping) or pid not in _POOL_TO_AGENT_LABEL:
                continue
            agent, label = _POOL_TO_AGENT_LABEL[pid]
            deficit = _num(pinfo.get("deficit_pct_per_hour"))
            excluded = pinfo.get("excluded")
            status = "near_cap" if excluded == "no_capacity" else "cool"
            # Construct a clean cool row carrying the exact recorded deficit.
            req = 1.0
            burn = (req - deficit) if deficit is not None else None
            pools[pid] = {
                "route": {"agent": agent, "account": label},
                "status": status,
                "target_model": "rolling",
                "weekly_resets_at": (now + timedelta(hours=72)).isoformat(),
                "used_pct": 50.0,
                "required_burn_pct_per_hour": req,
                "burn_pct_per_hour": burn,
                "burn_3h_pct_per_hour": burn,
                "pace_deficit_pct_per_hour": deficit,
            }
    if not pools:
        return None
    return {"generated_at": now.isoformat(), "pools": pools}


def replay_models_and_jobs(
    rows: Sequence[Mapping[str, Any]], *, rule: str = "recorded",
) -> dict[str, Any]:
    """Measure how often model and job did not fit ``job_routing.yaml``."""
    table = job_routing.load_table()
    catalog = load_model_catalog()

    total_shadow = 0
    judged = 0
    match_true = 0
    match_false = 0
    not_in_tiers = 0
    in_tier_diff_model = 0
    same_model_diff_pool = 0
    no_eligible_model = 0
    reviewer_resolver = 0
    other_unjudged = 0
    not_in_tiers_breakdown: Counter[tuple[str, str]] = Counter()
    mismatch_clusters: Counter[tuple[str, str, str]] = Counter()

    for r in rows:
        js = r.get("job_shadow")
        if not isinstance(js, Mapping):
            continue
        total_shadow += 1
        kind = js.get("job_kind")
        actual_model = js.get("actual_model")
        actual_pool = js.get("actual_pool")
        shadow_model = js.get("model")
        shadow_pool = js.get("pool")
        reason = js.get("reason")
        match = js.get("match")

        if kind == "code_review" or reason == "reviewer_resolver":
            reviewer_resolver += 1
            continue

        if rule == "live" and isinstance(kind, str) and kind in table["jobs"]:
            now = _parse_iso(r.get("started_at")) or datetime.now(UTC)
            budget = _reconstruct_shadow_budget(js, now)
            canon_actual = canonical_model_id(str(actual_model), catalog) if actual_model else None
            # For live replay of table fit, re-evaluate choose() against the current table.
            res = job_routing.choose(
                kind,
                table,
                catalog,
                budget,
                named_model=canon_actual,
                author_model=str(r.get("review_author_model")) if r.get("review_author_model") else None,
                now=now,
            )
            shadow_model = res.get("model")
            shadow_pool = res.get("pool")
            reason = res.get("reason")
            if shadow_model and actual_model:
                match = (canon_actual, actual_pool) == (shadow_model, shadow_pool)
            else:
                match = None

        if match is True:
            judged += 1
            match_true += 1
            continue
        if match is None:
            if reason == "no_eligible_model":
                no_eligible_model += 1
                mismatch_clusters[(str(kind), str(actual_model or "none"), "no_eligible_model")] += 1
            else:
                other_unjudged += 1
            continue

        judged += 1
        match_false += 1
        job_spec = table["jobs"].get(kind) if isinstance(kind, str) else None
        tiers = [m for t in (job_spec or {}).get("tiers", []) for m in t]
        canon = canonical_model_id(str(actual_model), catalog) if actual_model else None

        if canon == shadow_model:
            same_model_diff_pool += 1
            mismatch_clusters[(str(kind), str(canon), f"pool {actual_pool} vs {shadow_pool}")] += 1
        elif canon in tiers:
            in_tier_diff_model += 1
            mismatch_clusters[(str(kind), str(canon), f"in-tier vs {shadow_model}")] += 1
        else:
            not_in_tiers += 1
            not_in_tiers_breakdown[(str(kind), str(canon or actual_model))] += 1
            mismatch_clusters[(str(kind), str(canon or actual_model), "not in job tiers")] += 1

    return {
        "rule": rule,
        "total_with_shadow": total_shadow,
        "reviewer_resolver": reviewer_resolver,
        "judged": judged,
        "match_true": match_true,
        "match_false": match_false,
        "match_false_pct": round(100.0 * match_false / judged, 1) if judged else 0.0,
        "model_not_in_job_tiers": not_in_tiers,
        "in_tier_diff_model": in_tier_diff_model,
        "same_model_diff_pool": same_model_diff_pool,
        "no_eligible_model": no_eligible_model,
        "other_unjudged": other_unjudged,
        "top_not_in_tiers": [
            {"job_kind": k, "model": m, "count": c}
            for (k, m), c in not_in_tiers_breakdown.most_common(10)
        ],
        "top_mismatch_clusters": [
            {"job_kind": k, "actual_model": m, "detail": d, "count": c}
            for (k, m, d), c in mismatch_clusters.most_common(10)
        ],
    }


def measure_overrides(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Count how often hand-set overrides decided account, server, pace or admission."""
    total_tasks = len(rows)
    account_total = 0
    account_explicit = 0
    account_route_py = 0
    account_unstated = 0
    placement_total = 0
    server_explicit = 0
    pace_overrides = 0
    force_admission = 0
    any_override = 0

    for r in rows:
        task_overridden = False
        ac = r.get("account_choice")
        if isinstance(ac, Mapping):
            account_total += 1
            if ac.get("source") == "explicit":
                account_explicit += 1
                task_overridden = True
                reason = ac.get("reason")
                if reason is None:
                    account_unstated += 1
                elif "route.py" in str(reason):
                    account_route_py += 1
        pl = r.get("placement")
        if isinstance(pl, Mapping):
            placement_total += 1
            if pl.get("reason") == "--server":
                server_explicit += 1
                task_overridden = True
            if pl.get("overridden"):
                force_admission += 1
                task_overridden = True
        if r.get("pace_override"):
            pace_overrides += 1
            task_overridden = True
        if task_overridden:
            any_override += 1

    return {
        "total_tasks": total_tasks,
        "any_override_tasks": any_override,
        "any_override_pct": round(100.0 * any_override / total_tasks, 1) if total_tasks else 0.0,
        "account_total": account_total,
        "explicit_account_pins": account_explicit,
        "explicit_account_pct": round(100.0 * account_explicit / account_total, 1) if account_total else 0.0,
        "explicit_account_from_route_py": account_route_py,
        "explicit_account_unstated": account_unstated,
        "placement_total": placement_total,
        "explicit_server_pins": server_explicit,
        "explicit_server_pct": round(100.0 * server_explicit / placement_total, 1) if placement_total else 0.0,
        "pace_overrides": pace_overrides,
        "pace_override_pct": round(100.0 * pace_overrides / total_tasks, 1) if total_tasks else 0.0,
        "force_admission_overrides": force_admission,
    }


def extract_worst_cases(
    accounts: Mapping[str, Any],
    allowances: Mapping[str, Any],
    servers: Mapping[str, Any],
    models: Mapping[str, Any],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Build up to ``limit`` plain-word worst cases ranked by operational impact."""
    cases: list[tuple[float, dict[str, Any]]] = []

    # 1. Early runouts and large expirations from allowance windows.
    for pid, wins in (allowances.get("accounts") or {}).items():
        for w in wins:
            exp = w.get("expired_pct")
            early = w.get("ran_out_early_hours")
            status = w.get("status")
            if early is not None and early >= 2.0:
                cases.append((
                    50.0 + early * 3.0,
                    {
                        "category": "account_runout",
                        "summary": (
                            f"{pid} ({status} window ending {w.get('resets_at') or w.get('last_at')}) "
                            f"{'ran out' if status == 'completed' else 'projected to run out'} "
                            f"{early:.1f} hours early (reached {w['max_used_pct']:.1f}%)."
                        ),
                    },
                ))
            if exp is not None and exp >= 10.0:
                cases.append((
                    45.0 + exp * 2.0,
                    {
                        "category": "account_expiry",
                        "summary": (
                            f"{pid} ({status} window ending {w.get('resets_at') or w.get('last_at')}) "
                            f"{'let' if status == 'completed' else 'projected to let'} "
                            f"{exp:.1f}% of weekly allowance expire unused (at {w['used_end_pct']:.1f}%)."
                        ),
                    },
                ))

    # 2. Bursts of choices to a too_fast account while a sibling had room.
    by_pool_day: dict[tuple[str, str, bool], list[dict[str, Any]]] = defaultdict(list)
    for inc in accounts.get("incidents") or ():
        key = (str(inc.get("chosen_pool") or inc.get("agent")), str(inc.get("at", ""))[:10], bool(inc.get("unpinned")))
        by_pool_day[key].append(inc)
    for (pool, day, unpinned), items in by_pool_day.items():
        if len(items) < 3:
            continue
        first_t, last_t = items[0]["at"][11:16], items[-1]["at"][11:16]
        sib_pool = items[-1]["relievers"][0]["pool"] if items[-1].get("relievers") else "sibling"
        sib_v = items[-1]["relievers"][0]["verdict"] if items[-1].get("relievers") else "ok"
        kind_s = "unpinned" if unpinned else "hand-pinned"
        cases.append((
            40.0 + len(items) * 2.5,
            {
                "category": "too_fast_burst",
                "summary": (
                    f"{day} {first_t}-{last_t} UTC: {len(items)} {kind_s} tasks went to {pool} "
                    f"(too_fast) while {sib_pool} ({sib_v}) had room."
                ),
            },
        ))

    if accounts.get("unpinned_both_too_fast_picked_worse", 0) >= 5:
        n = int(accounts["unpinned_both_too_fast_picked_worse"])
        cases.append((
            55.0 + n,
            {
                "category": "reset_jitter_tie",
                "summary": (
                    f"{n} unpinned tasks picked the more overloaded account when both siblings were "
                    "too_fast because their resets differed by seconds."
                ),
            },
        ))

    # 3. Worst server waits while the other server had room.
    avoidable_waits = [w for w in (servers.get("top_waits") or ()) if w["avoidable"] and w["wait_min_other_room"] >= 10.0]
    if avoidable_waits:
        total_av = servers.get("avoidable_wait_minutes", 0.0)
        top_w = avoidable_waits[0]
        cases.append((
            85.0 + total_av * 0.2,
            {
                "category": "server_wait",
                "summary": (
                    f"{len(avoidable_waits)} placeable tasks waited {total_av:.1f} avoidable min on main "
                    f"(worst: {top_w['task_id']}, {top_w['wait_min_other_room']:.1f} min on {top_w['reason']}) "
                    "while the second server had room."
                ),
            },
        ))
    repo_waits = [w for w in (servers.get("top_waits") or ()) if not w["avoidable"] and w["wait_min_other_room"] >= 15.0]
    if repo_waits:
        w0 = repo_waits[0]
        cases.append((
            55.0 + w0["wait_min_other_room"],
            {
                "category": "server_wait",
                "summary": (
                    f"Task {w0['task_id']} waited {w0['wait_min_other_room']:.1f} min on {w0['reason']} "
                    "(main-only repo) while the second server had room."
                ),
            },
        ))
    if servers.get("peer_load_above_aim_refusals", 0) >= 20:
        cases.append((
            70.0 + servers["peer_load_above_aim_refusals"] * 0.3,
            {
                "category": "server_imbalance",
                "summary": (
                    f"Fill-peer-first drove the second server above load aim {servers['peer_load_above_aim_refusals']} "
                    f"times (and main hit {servers['main_load_defer_errors']} load deferrals)."
                ),
            },
        ))

    # 4. Biggest model/job table mismatch clusters.
    for cl in (models.get("top_mismatch_clusters") or ())[:3]:
        if cl["count"] >= 100:
            cases.append((
                48.0 + min(60.0, cl["count"] * 0.1),
                {
                    "category": "model_job_mismatch",
                    "summary": (
                        f"{cl['count']} {cl['job_kind']} tasks ran {cl['actual_model']} "
                        f"({cl['detail']} against job_routing.yaml)."
                    ),
                },
            ))

    cases.sort(key=lambda item: (-item[0], item[1]["summary"]))
    return [item[1] for item in cases[:limit]]


def evaluate(
    choices_path: Path,
    *,
    usage_path: Path | None = None,
    start_queue_path: Path | None = None,
    window_hours: float | None = 96.0,
    rule: str = "recorded",
    worst_limit: int = 10,
) -> dict[str, Any]:
    """Run all five replay metrics for one rule (``recorded`` or ``live``)."""
    rows, start_dt, end_dt, total_in_file = load_choices(choices_path, window_hours=window_hours)
    usage_rows = load_usage_history(usage_path)
    queue_events = load_start_queue_log(start_queue_path, reference=end_dt)

    accounts = replay_accounts(rows, rule=rule)
    allowances = measure_allowances(
        rows, usage_rows, flips=accounts["flips"] if rule == "live" else None,
    )
    servers = replay_servers(rows, queue_events, rule=rule)
    models = replay_models_and_jobs(rows, rule=rule)
    overrides = measure_overrides(rows)
    worst = extract_worst_cases(accounts, allowances, servers, models, limit=worst_limit)

    return {
        "rule": rule,
        "window_hours": window_hours,
        "window_start": start_dt.isoformat() if start_dt else None,
        "window_end": end_dt.isoformat() if end_dt else None,
        "rows_in_file": total_in_file,
        "rows_in_window": len(rows),
        "accounts": {k: v for k, v in accounts.items() if k not in ("flips", "incidents")},
        "allowances": allowances,
        "servers": servers,
        "models_and_jobs": models,
        "overrides": overrides,
        "worst_cases": worst,
    }


def format_markdown(
    recorded: Mapping[str, Any],
    live: Mapping[str, Any] | None = None,
) -> str:
    """Format a compact Markdown baseline (or before/after comparison) table."""
    header = (
        f"# Routing Replay ({recorded['rows_in_window']} tasks, "
        f"{(recorded['window_start'] or '')[:16]} to {(recorded['window_end'] or '')[:16]} UTC)"
    )
    lines: list[str] = [header, ""]

    ra, rs, rm, ro = recorded["accounts"], recorded["servers"], recorded["models_and_jobs"], recorded["overrides"]
    if live is not None:
        la, ls, lm = live["accounts"], live["servers"], live["models_and_jobs"]
        lines.extend([
            "| Metric | Recorded | Live rule |",
            "| --- | --- | --- |",
            f"| Unpinned to `too_fast` while sibling had room | {ra['unpinned_too_fast_while_sibling_has_room']} / {ra['unpinned_total']} | {la['unpinned_too_fast_while_sibling_has_room']} / {la['unpinned_total']} |",
            f"| Explicit-pin to `too_fast` while sibling had room | {ra['explicit_too_fast_while_sibling_has_room']} / {ra['explicit_matched_to_snapshot']} | {la['explicit_too_fast_while_sibling_has_room']} / {la['explicit_matched_to_snapshot']} |",
            f"| Both `too_fast`, picked worse sibling | {ra['unpinned_both_too_fast_picked_worse']} | {la['unpinned_both_too_fast_picked_worse']} |",
            f"| Waited while other server had room (min) | {rs['waited_while_other_server_had_room_minutes']:.1f} (avoidable: {rs['avoidable_wait_minutes']:.1f}) | {ls['waited_while_other_server_had_room_minutes']:.1f} (avoidable: {ls['avoidable_wait_minutes']:.1f}) |",
            f"| Server load refusals (peer / main) | {rs['peer_load_above_aim_refusals']} / {rs['main_load_defer_errors']} | {ls['peer_load_above_aim_refusals']} / {ls['main_load_defer_errors']} |",
            f"| Model/job mismatch (`job_shadow` false) | {rm['match_false']} / {rm['judged']} ({rm['match_false_pct']}%) | {lm['match_false']} / {lm['judged']} ({lm['match_false_pct']}%) |",
            f"| Model not in job tiers / no eligible model | {rm['model_not_in_job_tiers']} / {rm['no_eligible_model']} | {lm['model_not_in_job_tiers']} / {lm['no_eligible_model']} |",
            f"| Hand-set override decided (any / account / server / pace) | {ro['any_override_tasks']} ({ro['any_override_pct']}%) / {ro['explicit_account_pins']} / {ro['explicit_server_pins']} / {ro['pace_overrides']} | 0 (if dispatcher decides) |",
        ])
    else:
        lines.extend([
            "| Metric | Recorded (96h) |",
            "| --- | --- |",
            f"| Unpinned to `too_fast` while sibling had room | {ra['unpinned_too_fast_while_sibling_has_room']} / {ra['unpinned_total']} ({ra['unpinned_too_fast_by_agent']}) |",
            f"| Explicit-pin to `too_fast` while sibling had room | {ra['explicit_too_fast_while_sibling_has_room']} / {ra['explicit_matched_to_snapshot']} ({ra['explicit_too_fast_by_agent']}) |",
            f"| Both `too_fast`, picked worse sibling | {ra['unpinned_both_too_fast_picked_worse']} |",
            f"| Waited while other server had room (min) | {rs['waited_while_other_server_had_room_minutes']:.1f} min across {rs['tasks_waited_other_room']} tasks (avoidable: {rs['avoidable_wait_minutes']:.1f} min, main-only repo: {rs['main_only_repo_wait_minutes']:.1f} min) |",
            f"| Model/job did not fit table (`match: false`) | {rm['match_false']} / {rm['judged']} ({rm['match_false_pct']}%): {rm['model_not_in_job_tiers']} not in tiers, {rm['in_tier_diff_model']} in-tier diff model, {rm['same_model_diff_pool']} diff pool (+{rm['no_eligible_model']} no eligible model) |",
            f"| Hand-set override decided | {ro['any_override_tasks']} / {ro['total_tasks']} ({ro['any_override_pct']}%): {ro['explicit_account_pins']}/{ro['account_total']} account pins ({ro['explicit_account_pct']}%), {ro['explicit_server_pins']}/{ro['placement_total']} server pins ({ro['explicit_server_pct']}%), {ro['pace_overrides']} pace overrides ({ro['pace_override_pct']}%), {ro['force_admission_overrides']} force-admission |",
        ])

    lines.extend(["", "## Allowance Expired or Ran Out Early Per Account", ""])
    lines.append("| Pool | Window | Status | Used (%) | Expired (%) | Ran Out Early (h) |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for pid, wins in sorted((recorded["allowances"].get("accounts") or {}).items()):
        for w in wins:
            exp_s = f"{w['expired_pct']:.1f}%" if w["expired_pct"] is not None else "n/a"
            early_s = f"{w['ran_out_early_hours']:.1f}h" if w["ran_out_early_hours"] is not None else "n/a"
            lines.append(
                f"| {pid} | {(w['resets_at'] or w['last_at'])[:16]} | {w['status']} ({w['verdict']}) "
                f"| {w['used_start_pct']:.1f} -> {w['used_end_pct']:.1f} | {exp_s} | {early_s} |"
            )

    lines.extend(["", "## Ten Worst Cases", ""])
    for idx, case in enumerate(recorded["worst_cases"], start=1):
        lines.append(f"{idx}. {case['summary']}")
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.routing_replay",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__,
        epilog=(
            "Examples:\n"
            "  python -m lu_machinery.ops.routing_replay --choices choices-96h.jsonl "
            "--usage-history usage-history.jsonl --start-queue start-queue.log\n"
            "  python -m lu_machinery.ops.routing_replay --choices choices-96h.jsonl --rule both --json\n"
            "Outputs: Markdown table or JSON report on stdout.\n"
            "Exit codes: 0 success, 1 unreadable input, 2 usage error.\n"
            "Related: docs/runbooks/claude-account-routing.md, docs/runbooks/placement.md"
        ),
    )
    parser.add_argument("--choices", type=Path, required=True, help="path to exported choices JSONL")
    parser.add_argument("--usage-history", type=Path, default=None, help="optional usage-history JSONL")
    parser.add_argument("--start-queue", type=Path, default=None, help="optional start-queue log")
    parser.add_argument(
        "--window-hours", type=float, default=96.0,
        help="trailing hours to include from latest task timestamp (default: 96; 0 for all rows)",
    )
    parser.add_argument(
        "--rule", choices=("recorded", "live", "both"), default="both",
        help="replay recorded decisions, live codebase rules, or both side by side (default: both)",
    )
    parser.add_argument("--worst", type=int, default=10, help="number of worst cases to list (default: 10)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    window_hours = None if args.window_hours <= 0 else args.window_hours
    try:
        if args.rule == "recorded":
            rec = evaluate(
                args.choices, usage_path=args.usage_history, start_queue_path=args.start_queue,
                window_hours=window_hours, rule="recorded", worst_limit=args.worst,
            )
            print(json.dumps(rec, indent=2) if args.json else format_markdown(rec))
        elif args.rule == "live":
            live = evaluate(
                args.choices, usage_path=args.usage_history, start_queue_path=args.start_queue,
                window_hours=window_hours, rule="live", worst_limit=args.worst,
            )
            print(json.dumps(live, indent=2) if args.json else format_markdown(live))
        else:
            rec = evaluate(
                args.choices, usage_path=args.usage_history, start_queue_path=args.start_queue,
                window_hours=window_hours, rule="recorded", worst_limit=args.worst,
            )
            live = evaluate(
                args.choices, usage_path=args.usage_history, start_queue_path=args.start_queue,
                window_hours=window_hours, rule="live", worst_limit=args.worst,
            )
            payload = {"recorded": rec, "live": live}
            print(json.dumps(payload, indent=2) if args.json else format_markdown(rec, live))
    except (OSError, ValueError) as exc:
        print(f"routing-replay: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
