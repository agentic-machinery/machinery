"""Watch subscription allowance and start prepared work (#2906, #3408).

Runs every ten minutes from the existing quota-history timer using only cached Monitor
readings and observed ``quota_history`` samples. Never probes a provider, never touches
paid API credits without an explicit opt-in rule in ``pool_pace.yaml``, never invents
busywork. Dispatch owns admission and placement.

It also tells ``claude-cto`` when a pool burns faster than it can sustain to its refill, or sits idle with
allowance it will lose at the refill, and names the tasks behind it (#2955).
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import fcntl
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.agent_runtime.agy_accounts import is_claude_gpt_model
from lu_machinery.api import subscriptions
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import configured_state_root
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir
from lu_machinery.dispatcher import pool_pace, scope, store
from lu_machinery.dispatcher.pool_pace import FINAL_DAY_HOURS, TARGET_LEFT_PCT
from lu_machinery.fleet import credit_lane, quota_history

QUEUE_SCHEMA, STATE_SCHEMA = "account-watch-queue.v1", "account-watch-state.v1"
STATE_DIR_ENV, ROUTING_BUDGET_PATH = "LU_ACCOUNT_WATCH_STATE_DIR", "/api/state/routing-budget"
TICK_BUDGET_S, DISPATCH_TIMEOUT_S, NOTICE_TIMEOUT_S = 300, 120, 30
MAX_RESPONSE_BYTES, _JSON_MAX_DEPTH = 4 * 1024 * 1024, 64
WARN_HOURS, WARN_PROJECTED_LEFT_PCT = 48.0, 5.0
# Owner order 2026-12-20: in the last day before a reset, start prepared work until about TARGET_LEFT_PCT of the
# window would be left; in the last two hours a short job may still start, but nothing starts near 3% left.
FINAL_WINDOW_HOURS, STOP_LEFT_PCT, FINAL_MAX_DURATION_S = 2.0, 3.0, 1200
STOP_MINUTES, MAX_SESSION_USED_PCT = 20.0, 85.0
MIN_FLOOR_PCT = 100.0 - credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT
IDLE_ZERO_BURN_HOURS, TRAILING_BURN_HOURS, MIN_BURN_SPAN_S = 2.0, 6.0, 600.0
RESET_MATCH_TOLERANCE_S, MIN_DURATION_S, MAX_DURATION_S = 300.0, 60, 14400
# Overspend: the last hour burned this many times what the pool can sustain to its refill. Meters report whole
# percents, so one step in an hour reads as 1 pp/h; below the absolute floor a fast hour is not evidence.
OVERSPEND_RATIO, OVERSPEND_MIN_PP_PER_H = 1.5, 2.0
# Waste: an idle pool that now needs at least this burn, sustained, to use its allowance before the refill.
# An even weekly pace is 0.6 pp/h, so a pool that merely has not started yet stays quiet.
WASTE_REQUIRED_PP_PER_H = 1.0
# A pool that is only watched (subscriptions.watch_only_pools) is reported when it ends more than this before its reset.
EARLY_END_S = 86400.0

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Dispatcher codes that name the job itself: its brief, options, card or model. The same request cannot pass later.
# Exit 2 alone proves nothing, because a Git or GitHub failure exits 2 as well.
_PERMANENT_REFUSAL_RE = re.compile(
    r"(?:^|[:|] )(?:brief_(?!base_unreadable|clause_invalid: cannot load)[a-z0-9_]+"
    r"|invalid_(?:agent_model|job_kind_for_mode|owned_paths|worklist_route)\b|worklist requires )"
    r"|MECHANICAL_TASK_REFUSED|has no ## Dependencies section|\(unparseable\)|in the model catalog|model catalog (?:allows|lists|models\.)")
_ISSUE_REF_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[1-9][0-9]*$")
_ALLOWED_AGENTS = frozenset({"agy", "claude", "codex"})
_TRACKS = ("machinery", "A1", "history", "biography", "KubeDojo")
_WORK_FIELDS = {"mode", "job_kind", "track", "owned_paths"}
_API_KEY_LABELS = frozenset({"kk", "szb", "api", "openai-a", "openai-b", "gemini-a", "gemini-b"})
POOL_HISTORY_SLOT: dict[str, str] = {
    "agy:gemini": "antigravity", "agy:gemini:b": "agy:gemini:b",
    "agy:claude_gpt": "agy:claude_gpt", "agy:claude_gpt:b": "agy:claude_gpt:b",
    "claude:a": "claude:a", "claude:b": "claude:b", "codex:a": "codex:a", "codex:b": "codex:b", "grok": "grok",
}
POOL_ACCOUNT_FLAGS: dict[str, tuple[str, str]] = {
    "agy:gemini": ("--agy-account", "a"), "agy:gemini:b": ("--agy-account", "b"),
    "agy:claude_gpt": ("--agy-account", "a"), "agy:claude_gpt:b": ("--agy-account", "b"),
    "claude:a": ("--claude-account", "a"), "claude:b": ("--claude-account", "b"),
    "codex:a": ("--codex-account", "sub"), "codex:b": ("--codex-account", "b-sub"),
}
DispatchFn = Callable[[list[str]], tuple[int, str]]
NotifyFn = Callable[[str, str, str], bool]
_number, _moment = quota_history._number, quota_history._moment
def _utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class AccountWatchError(ValueError):
    """Raised when a standby queue entry or state path fails validation."""


def default_state_dir() -> Path:
    if override := os.environ.get(STATE_DIR_ENV):
        return Path(override)
    if (root := configured_state_root()) is not None:
        return state_paths.batch_state_path("account_watch", root=root)
    return Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")) / "learn-ukrainian" / "account-watch"


def _require_private(info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise AccountWatchError("unsafe_state_path")


def _open_state_dir(state_dir: Path) -> int:
    try:
        dir_fd = open_unit_dir(state_dir, create=True, directory_mode=0o700)
    except InstallError:
        raise AccountWatchError("unsafe_state_dir") from None
    if dir_fd is None:
        raise AccountWatchError("unsafe_state_dir")
    try:
        _require_private(os.fstat(dir_fd))
    except Exception:
        os.close(dir_fd)
        raise
    return dir_fd


@contextmanager
def _state_lock(state_dir: Path):
    dir_fd = _open_state_dir(state_dir)
    try:
        lock_fd = safe_open_below(dir_fd, "account_watch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except UnsafeEntryError:
        raise AccountWatchError("unsafe_state_lock") from None
    finally:
        os.close(dir_fd)
    with os.fdopen(lock_fd, "r+b") as handle:
        _require_private(os.fstat(handle.fileno()))
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_json(state_dir: Path, filename: str, default: dict[str, Any], *, strict: bool = False) -> dict[str, Any]:
    try:
        raw = (state_dir / filename).read_bytes()
    except FileNotFoundError:
        return copy.deepcopy(default)
    except OSError:
        if strict:
            raise AccountWatchError(f"unreadable_{filename}") from None
        return copy.deepcopy(default)
    try:
        data = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        if strict:
            raise AccountWatchError(f"corrupt_{filename}")
        return copy.deepcopy(default)
    return data


def _write_json(state_dir: Path, filename: str, payload: Mapping[str, Any]) -> None:
    data, dir_fd, tmp = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"), _open_state_dir(state_dir), f".{filename}.{os.getpid()}.tmp"
    try:
        fd = safe_open_below(dir_fd, tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            _require_private(os.fstat(handle.fileno()))
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    except UnsafeEntryError:
        raise AccountWatchError("unsafe_state_file") from None
    finally:
        os.close(dir_fd)


def sha256_file(path: Path) -> str:
    if not path.is_absolute():
        raise AccountWatchError("brief_path_must_be_absolute")
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except (OSError, ValueError) as exc:
        raise AccountWatchError(f"brief_unreadable: {exc.__class__.__name__}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise AccountWatchError("brief_not_regular_file")
    with os.fdopen(fd, "rb") as handle:
        digest = hashlib.sha256()
        while chunk := handle.read(65536):
            digest.update(chunk)
        return digest.hexdigest()


def _work_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    from lu_machinery.dispatcher.checks import check_worklist_job

    mode, kind, paths = raw.get("mode"), raw.get("job_kind"), raw.get("owned_paths")
    if not isinstance(mode, str) or raw.get("track") not in _TRACKS:
        raise AccountWatchError("invalid_mode_or_track")
    if not isinstance(paths, list):
        raise AccountWatchError("invalid_owned_paths")
    try:
        check_worklist_job(raw["agent"], raw["model"], mode, kind, paths)
    except ValueError as exc:
        raise AccountWatchError(str(exc)) from exc
    return {"mode": mode, "track": raw["track"], "job_kind": kind, "owned_paths": list(paths)}


def validate_queue_item(raw: Mapping[str, Any], *, check_brief: bool = True, legacy: bool = False) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise AccountWatchError("invalid_queue_item")
    item_id, repo, agent, model = raw.get("item_id"), raw.get("repo"), raw.get("agent"), raw.get("model")
    brief_path, brief_sha256, owner, issue_ref = raw.get("brief_path"), raw.get("brief_sha256"), raw.get("owner_coordinator"), raw.get("issue_ref")
    max_duration_s, expires_at = raw.get("max_duration_s"), _moment(raw.get("expires_at"))
    for ok, err in (
        (isinstance(item_id, str) and bool(_SLUG_RE.fullmatch(item_id)), "invalid_item_id"),
        (isinstance(repo, str) and bool(_SLUG_RE.fullmatch(repo)), "invalid_repo"),
        (isinstance(agent, str) and agent in _ALLOWED_AGENTS, "invalid_agent"),
        (isinstance(model, str) and bool(_MODEL_RE.fullmatch(model)), "invalid_model"),
        (isinstance(brief_path, str) and os.path.isabs(brief_path), "invalid_brief_path"),
        (isinstance(brief_sha256, str) and bool(_SHA256_RE.fullmatch(brief_sha256)), "invalid_brief_sha256"),
        (isinstance(owner, str) and bool(_SLUG_RE.fullmatch(owner)), "invalid_owner_coordinator"),
        (isinstance(issue_ref, str) and bool(_ISSUE_REF_RE.fullmatch(issue_ref)), "invalid_issue_ref"),
        (not isinstance(max_duration_s, bool) and isinstance(max_duration_s, int) and MIN_DURATION_S <= max_duration_s <= MAX_DURATION_S, "invalid_max_duration_s"),
        (expires_at is not None, "invalid_expires_at"),
    ):
        if not ok:
            raise AccountWatchError(err)
    assert isinstance(brief_path, str) and expires_at is not None
    if check_brief and sha256_file(Path(brief_path)) != brief_sha256:
        raise AccountWatchError("brief_sha256_mismatch")
    item = {
        "item_id": item_id, "repo": repo, "agent": agent, "model": model, "brief_path": brief_path,
        "brief_sha256": brief_sha256, "owner_coordinator": owner, "issue_ref": issue_ref, "max_duration_s": max_duration_s,
        "expires_at": _utc(expires_at), "created_at": _utc(_moment(raw.get("created_at")) or dt.datetime.now(dt.UTC)),
    }
    if raw.keys() - item.keys() - _WORK_FIELDS:
        raise AccountWatchError("unexpected_queue_field")
    # Only a stored row with *none* of these fields predates intake. Partial rows fail closed.
    if not legacy or _WORK_FIELDS.intersection(raw):
        item.update(_work_fields(raw))
    return item


def load_queue(state_dir: Path) -> list[dict[str, Any]]:
    data = _read_json(state_dir, "account_watch_queue.json", {"schema_version": QUEUE_SCHEMA, "items": []}, strict=True)
    items = data.get("items")
    if data.get("schema_version") != QUEUE_SCHEMA or not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise AccountWatchError("invalid_queue")
    return items


def enqueue_item(state_dir: Path, raw: Mapping[str, Any], *, now: dt.datetime | None = None) -> dict[str, Any]:
    item = validate_queue_item(raw, check_brief=True)
    if (expires := _moment(item["expires_at"])) is None or expires <= (now or dt.datetime.now(dt.UTC)):
        raise AccountWatchError("item_already_expired")
    cmd = _build_dispatch_command(None, item, f"aw-intake-{item['item_id']}", sys.executable)
    code, detail = _default_dispatch(cmd)
    if code:
        raise AccountWatchError(f"intake_dry_run_failed_exit_{code}")
    try:
        receipt = json_depth.loads(detail, max_depth=_JSON_MAX_DEPTH)
    except ValueError:
        receipt = None
    if not isinstance(receipt, dict) or receipt.get("worklist_brief_sha256") != item["brief_sha256"]:
        raise AccountWatchError("intake_receipt_invalid")
    with _state_lock(state_dir):
        items = load_queue(state_dir)
        state = _read_json(state_dir, "account_watch_state.json", {}, strict=True)
        reservations = state.get("dispatches", {}).values()
        if (any(existing.get("item_id") == item["item_id"] for existing in items)
                or any(d["item_id"] == item["item_id"] and (d.get("queue_pending") or d["status"] != "dispatched")
                       for d in reservations)):
            raise AccountWatchError("duplicate_item_id")
        if sha256_file(Path(item["brief_path"])) != item["brief_sha256"]:
            raise AccountWatchError("brief_sha256_mismatch")
        if expires <= (now or dt.datetime.now(dt.UTC)):
            raise AccountWatchError("item_already_expired")
        items.append(item)
        _write_json(state_dir, "account_watch_queue.json", {"schema_version": QUEUE_SCHEMA, "items": items})
    return item


def remove_item(state_dir: Path, item_id: str) -> bool:
    with _state_lock(state_dir):
        items = load_queue(state_dir)
        kept = [item for item in items if item.get("item_id") != item_id]
        if len(kept) == len(items):
            return False
        _write_json(state_dir, "account_watch_queue.json", {"schema_version": QUEUE_SCHEMA, "items": kept})
        return True


def pool_matches_item(pool: str, item: Mapping[str, Any]) -> bool:
    agent, model = item.get("agent"), item.get("model")
    if pool not in POOL_ACCOUNT_FLAGS or not isinstance(agent, str) or not isinstance(model, str):
        return False
    if pool in {"agy:gemini", "agy:gemini:b"}:
        return agent == "agy" and not is_claude_gpt_model(model)
    if pool in {"agy:claude_gpt", "agy:claude_gpt:b"}:
        return agent == "agy" and is_claude_gpt_model(model)
    return (pool.startswith("claude:") and agent == "claude") or (
        pool.startswith("codex:") and agent == "codex")


def credit_pool_auto_drain_allowed(pool_id: str, config: Mapping[str, Any] | None) -> tuple[bool, str]:
    credit_pools = (config or {}).get("credit_pools")
    if not isinstance(credit_pools, Mapping) or pool_id not in credit_pools:
        return False, "credit_pool_not_configured"
    entry = credit_pools[pool_id]
    opt = entry.get("credit_auto_drain") if isinstance(entry, Mapping) else None
    if not isinstance(opt, Mapping):
        return False, "credit_auto_drain_missing"
    if opt.get("enabled") is not True:
        return False, "credit_auto_drain_disabled"
    cap, ref = _number(opt.get("daily_usd_cap")), opt.get("owner_approval_ref")
    if cap is None or cap <= 0:
        return False, "credit_daily_usd_cap_invalid"
    return (True, "opted_in") if isinstance(ref, str) and ref.strip() else (False, "credit_owner_approval_ref_missing")


def _trailing_burn(samples: list[dict[str, Any]], slot: str, reset_at: dt.datetime, now: dt.datetime) -> tuple[float | None, bool]:
    cutoff, points = now - dt.timedelta(hours=TRAILING_BURN_HOURS), []
    for sample in samples:
        if sample.get("slot") != slot or sample.get("window") != "weekly" or sample.get("status") != "known":
            continue
        obs, used, s_reset = _moment(sample.get("source_observed_at") or sample.get("observed_at")), _number(sample.get("used_percent")), _moment(sample.get("resets_at"))
        if obs is None or used is None or obs < cutoff or obs > now:
            continue
        if s_reset is None or abs((s_reset - reset_at).total_seconds()) <= RESET_MATCH_TOLERANCE_S:
            points.append((obs, used))
    if len(points) < 2:
        return None, False
    points.sort(key=lambda pair: pair[0])
    seg = points[max((i for i in range(1, len(points)) if points[i][1] < points[i - 1][1]), default=0):]
    if len(seg) < 2 or (span_s := (seg[-1][0] - seg[0][0]).total_seconds()) < MIN_BURN_SPAN_S:
        return None, False
    delta = max(0.0, seg[-1][1] - seg[0][1])
    recent = [pt for pt in seg if pt[0] >= now - dt.timedelta(hours=IDLE_ZERO_BURN_HOURS)]
    flat_2h = (
        len(recent) >= 2 and (recent[-1][0] - recent[0][0]).total_seconds() >= IDLE_ZERO_BURN_HOURS * 3600.0 - 600.0
        and max(p[1] for p in recent) == min(p[1] for p in recent)
    ) or (delta == 0.0 and span_s >= IDLE_ZERO_BURN_HOURS * 3600.0)
    return delta * 3600.0 / span_s, flat_2h


def fetch_cached_budget(base_url: str, timeout_s: float = 10.0) -> dict[str, Any] | None:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    path = parsed.path.rstrip("/") + ROUTING_BUDGET_PATH
    conn = conn_cls(parsed.hostname, parsed.port, timeout=timeout_s)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        payload = json_depth.loads(resp.read(MAX_RESPONSE_BYTES).decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return payload if isinstance(payload, dict) else None


def _snapshot_stale(budget: Mapping[str, Any], now: dt.datetime) -> str | None:
    raw_diag = budget.get("diagnostics")
    diag: Mapping[str, Any] = raw_diag if isinstance(raw_diag, Mapping) else {}
    if diag.get("stale") is True:
        return "diagnostics_stale"
    threshold = _number(diag.get("stale_threshold_s")) or quota_history.ROUTING_BUDGET_MAX_AGE_S
    threshold = threshold if threshold > 0 else quota_history.ROUTING_BUDGET_MAX_AGE_S
    if diag.get("data_age_s") is not None and ((age := _number(diag.get("data_age_s"))) is None or age > threshold):
        return "data_age_exceeded"
    generated = _moment(budget.get("generated_at"))
    return "generated_at_stale" if generated is None or not 0 <= (now - generated).total_seconds() <= threshold else None


def forecast_pool(
    pool: str, row: Mapping[str, Any], pool_cfg: Mapping[str, Any] | None,
    samples: list[dict[str, Any]], *, now: dt.datetime,
) -> dict[str, Any]:
    raw_session, in_flight = row.get("session"), row.get("in_flight")
    session: Mapping[str, Any] = raw_session if isinstance(raw_session, Mapping) else {}
    base: dict[str, Any] = {
        "pool": pool, "status": row.get("status"), "guard_reason": None, "used_pct": None, "remaining_pct": None,
        "floor_pct": None, "spendable_pct": None, "effective_burn_pct_per_hour": None, "hours_to_target": None,
        "projected_left_pct": None, "hours_to_drain": None, "target_at": None, "window_resets_at": None,
        "session_used_pct": _number(session.get("used_pct")),
        "in_flight": in_flight if isinstance(in_flight, int) and not isinstance(in_flight, bool) else None,
    }
    for cond, reason in (
        (row.get("conserve") is True or row.get("pace_reason") == "conserve", "conserve"),
        (row.get("pace_reason") == "cto_reserve", "cto_reserve"),
        (row.get("stale") is True or row.get("status") == "unknown", "stale_or_unknown"),
        (row.get("status") == "near_cap", str(row.get("pace_reason") or "near_cap")),
    ):
        if cond:
            return {**base, "guard_reason": reason}
    used = _number(row.get("used_pct")) if row.get("status") == "cool" else None
    if used is None or not 0.0 <= used <= 100.0:
        return {**base, "guard_reason": "stale_or_unknown"}
    reset_at, target_at = _moment(row.get("weekly_resets_at") or row.get("resets_at")), _moment(row.get("target_at"))
    target_at = target_at or reset_at
    if target_at is None or target_at <= now:
        return {**base, "guard_reason": "reset_unknown_or_passed"}

    cto_res = _number(row.get("cto_reserve_pct")) or 0.0
    cfg_owner = _number((pool_cfg or {}).get("owner_reserve_pct"))
    owner_res = cfg_owner if cfg_owner is not None else (_number(row.get("owner_reserve_pct")) or 0.0)
    floor_pct = subscriptions.protected_balance(row, owner_res)
    remaining, spendable = max(0.0, 100.0 - used), max(0.0, max(0.0, 100.0 - used) - floor_pct)
    wb = _number(row.get("burn_pct_per_hour"))
    wb = wb if wb is not None and wb >= 0 else None
    tb, flat_2h = _trailing_burn(samples, POOL_HISTORY_SLOT.get(pool, pool), reset_at or target_at, now)
    burn = 0.0 if (base["in_flight"] == 0 and flat_2h) else (
        min(wb, tb) if wb is not None and tb is not None else (wb if wb is not None else (tb or 0.0))
    )
    hours = (target_at - now).total_seconds() / 3600.0
    projected = max(0.0, spendable - burn * hours)
    guard = None if spendable > 0.0 else (
        "owner_reserve" if owner_res >= cto_res and owner_res > MIN_FLOOR_PCT
        else "cto_reserve" if cto_res > MIN_FLOOR_PCT else "floor_reserve"
    )
    return {
        **base, "guard_reason": guard, "used_pct": used, "remaining_pct": round(remaining, 3),
        "floor_pct": round(floor_pct, 3), "spendable_pct": round(spendable, 3), "effective_burn_pct_per_hour": round(burn, 4),
        "hours_to_target": round(hours, 3), "projected_left_pct": round(projected, 3),
        "hours_to_drain": round(spendable / (2.0 if pool.startswith("codex") else 1.5), 3),
        "target_at": _utc(target_at), "window_resets_at": _utc(reset_at or target_at),
    }


def burn_alert(row: object, fc: Mapping[str, Any], *, now: dt.datetime) -> tuple[str, str] | None:
    """``(kind, sentence)`` when the last hour's measured burn is unsustainable or wasteful, else None.

    ``row`` is ``measured_burn`` from the pool's routing-budget row. An unknown burn, percent or refill time says nothing
    either way. Overspend holds whatever guard the pool is under; waste only where work may still be sent.
    """
    if not isinstance(row, Mapping) or row.get("reading_state") != "known":
        return None
    read_at = _moment(row.get("read_at"))
    if read_at is None or (now - read_at).total_seconds() > quota_history.ROUTING_BUDGET_MAX_AGE_S:
        return None
    raw_burn = row.get("burn")
    hour = raw_burn.get("1h") if isinstance(raw_burn, Mapping) else None
    burn = _number(hour.get("pp_per_hour")) if isinstance(hour, Mapping) else None
    left, reset = _number(row.get("remaining_pct")), _moment(row.get("resets_at"))
    if burn is None or left is None or reset is None or reset <= now:
        return None
    hours = (reset - now).total_seconds() / 3600.0
    if left > 0 and burn >= OVERSPEND_MIN_PP_PER_H and burn >= OVERSPEND_RATIO * left / hours:
        return "overspend", (f"burned {burn:.1f} pp/h in the last hour but can sustain {left / hours:.1f} pp/h: "
                             f"{left:.0f}% left lasts {left / burn:.1f}h and the refill is in {hours:.1f}h ({_utc(reset)}).")
    spendable = _number(fc.get("spendable_pct"))
    if (burn <= 0 and fc.get("guard_reason") is None and fc.get("in_flight") == 0 and spendable is not None
            and spendable >= WARN_PROJECTED_LEFT_PCT and spendable >= WASTE_REQUIRED_PP_PER_H * hours):
        return "waste", (f"is idle and will refill in {hours:.1f}h ({_utc(reset)}) with {spendable:.0f}% unused; "
                         f"using it needs {spendable / hours:.1f} pp/h from now.")
    return None


def early_end(row: Mapping[str, Any]) -> str | None:
    """The page's forecast sentence when the allowance ends more than a day before its reset, else None."""
    forecast = subscriptions.public_forecast(row.get("unspent_headroom"))
    if forecast["status"] != "runs_out":
        return None
    early_s = _number(forecast.get("resets_in_s" if forecast["reason"] == "weekly_used_up" else "short_s"))
    return forecast["text"] if early_s is not None and early_s > EARLY_END_S else None


def top_consumers_text(row: object) -> str:
    """The pool's heaviest tasks of the last hour in one line, built from named fields of the public projection."""
    consumers = row.get("consumers") if isinstance(row, Mapping) else None
    if not isinstance(consumers, Mapping):
        return "Top consumers: unknown."
    named, raw = [], consumers.get("top_consumers")
    for item in raw[:5] if isinstance(raw, list) else []:
        if not isinstance(item, Mapping) or (share := _number(item.get("share_pct"))) is None:
            continue
        task = item.get("task")
        who = [str(item.get(key)) for key in ("role", "model", "lane") if item.get(key)]
        mark = "~" if item.get("estimated") is True else ""
        named.append(f"{task if isinstance(task, str) else 'unknown task'} ({', '.join(who)}) {mark}{share:.0f}%")
    unmeasured = _number(consumers.get("unmeasured_tasks")) or 0
    text = f"Top consumers, last hour, share of measured tokens: {'; '.join(named) or 'none'}."
    return text + (f" {unmeasured:.0f} more task(s) report no usage yet." if unmeasured else "")


def _default_dispatch(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd, capture_output=True, text=True, timeout=DISPATCH_TIMEOUT_S, check=False, errors="replace",
        )
        output = proc.stdout.strip()[:4096]
        if proc.returncode and "worklist_refused " in output:
            # A refused brief or option leaves no task record. Its cause is only the last line of stderr.
            cause = (proc.stderr.strip().splitlines() or [""])[-1]
            if cause.startswith("dispatcher: "):
                output += "\n" + cause
        return proc.returncode, output
    except subprocess.TimeoutExpired as exc:
        # The dispatcher announces its admission hold before preparing the checkout.
        return 124, (exc.stdout or b"").decode(errors="replace").strip()[:4096]
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _default_notify(recipient: str, body: str, idempotency_key: str) -> bool:
    cmd = [sys.executable, "-I", "-m", "lu_machinery.fleet_comms", "channel", "publish", "cto", "-",
           "--sender", "account-watch", "--source", "account-watch", "--recipient", recipient, "--idempotency-key", idempotency_key]
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd, input=body + "\n", capture_output=True, text=True, timeout=NOTICE_TIMEOUT_S, check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _build_dispatch_command(pool: str | None, item: Mapping[str, Any], task_id: str, python_bin: str) -> list[str]:
    mode = item.get("mode", "read-only")
    cmd = [python_bin, "-I", "-m", "lu_machinery.dispatch", "dispatch",
           "--agent", str(item["agent"]), "--model", str(item["model"]), "--mode", mode,
           "--repo", str(item["repo"]), "--worktree", "--hard-timeout", str(item["max_duration_s"]),
           "--task-id", task_id, "--prompt-file", str(item["brief_path"]), "--brief-sha256", item["brief_sha256"], "--no-queue"]
    if "job_kind" in item:
        cmd.extend(["--task-card", item["issue_ref"], "--job-kind", item["job_kind"]])
        paths, _ = scope.with_generated_outputs(item["owned_paths"], item["repo"])
        cmd.extend(f"--owned-path={path}" for path in paths)
        if pool is not None:
            cmd.append("--worklist-start")
            if paths:
                cmd.append("--refuse-on-overlap")
    if pool is None:
        cmd.extend(["--dry-run", "--worklist-intake"])
    else:
        if not pool_matches_item(pool, item) or (mode != "read-only" and "job_kind" not in item):
            raise AccountWatchError("ineligible_standby_job")
        flag_pair = POOL_ACCOUNT_FLAGS[pool]
        if flag_pair[1] in _API_KEY_LABELS:
            raise AccountWatchError("api_key_label_refused")
        cmd.extend([flag_pair[0], flag_pair[1], "--account-reason", f"account-watch {pool}"])
    return cmd


def _same_reset_window(stored_iso: object, current: dt.datetime | None) -> bool:
    stored = _moment(stored_iso)
    if stored is None or current is None:
        return False
    return abs((stored - current).total_seconds()) <= RESET_MATCH_TOLERANCE_S


def _prior_start_may_run(prior: dict, now: dt.datetime) -> bool:
    """A reset alone cannot resolve an uncertain launch."""
    if prior.get("status") != "dispatched":
        return True
    started, duration = _moment(prior.get("dispatched_at")), _number(prior.get("max_duration_s"))
    if started is None or duration is None:  # pre-duration receipts held their reset window
        return now < (_moment(prior.get("window_resets_at")) or dt.datetime.max.replace(tzinfo=dt.UTC))
    return now < started + dt.timedelta(seconds=duration, minutes=STOP_MINUTES)


_ALERT_VERDICTS: dict[str, str] = {
    "too_fast": "overspend",
    "too_slow": "waste",
}


def _verdict_hold_seconds(config: Mapping[str, Any] | None) -> float | None:
    if not isinstance(config, Mapping):
        return None
    watch = config.get("account_watch")
    if watch is not None and not isinstance(watch, Mapping):
        return None
    raw = (watch["verdict_hold_seconds"] if isinstance(watch, Mapping) and "verdict_hold_seconds" in watch
           else ((subscriptions.pace_config_or_none() or {}).get("account_watch") or {}).get("verdict_hold_seconds"))
    hold = _number(raw)
    return hold if hold is not None and hold > 0 else None


def _observe_verdict(
    state: dict[str, Any], pool: str, verdict: Mapping[str, Any], now: dt.datetime, hold_s: float,
    recipients: list[str], note: Callable[..., None], *, dry_run: bool,
) -> None:
    curr_v = str(verdict["verdict"])
    if curr_v == "unknown":
        return
    raw_last, raw_pending = state.get("last_verdicts"), state.get("verdict_pending")
    last: dict[str, Any] = raw_last if isinstance(raw_last, dict) else {}
    pending: dict[str, Any] = raw_pending if isinstance(raw_pending, dict) else {}
    if not dry_run:
        state["last_verdicts"], state["verdict_pending"] = last, pending
    prev_v = last.get(pool)
    if not isinstance(prev_v, str) or curr_v == prev_v:
        if not dry_run:
            last[pool] = curr_v
            pending.pop(pool, None)
        return
    now_s, gap_s = now.replace(microsecond=0), min(hold_s / 2, 2 * quota_history.ROUTING_BUDGET_MAX_AGE_S)
    raw_entry = pending.get(pool)
    entry = raw_entry if isinstance(raw_entry, Mapping) and raw_entry.get("verdict") == curr_v else None
    since, seen = (_moment(entry.get("since")), _moment(entry.get("seen_at"))) if entry is not None else (None, None)
    raw_pseq = entry.get("seq") if entry is not None else None
    pseq = raw_pseq if type(raw_pseq) is int and raw_pseq > 0 else None
    if since is None or seen is None or seen < since or now_s < seen or (now_s - seen).total_seconds() > gap_s:
        since, pseq = now_s, None
    if not dry_run:
        pending[pool] = {"verdict": curr_v, "since": _utc(since), "seen_at": _utc(now_s),
                         **({"seq": pseq} if pseq is not None else {})}
    if (now_s - since).total_seconds() < hold_s:
        return
    if (notice_kind := _ALERT_VERDICTS.get(curr_v)) is not None:
        raw_seq_map = state.get("verdict_seq")
        seq_map: dict[str, Any] = raw_seq_map if isinstance(raw_seq_map, dict) else {}
        raw_seq = seq_map.get(pool)
        base_seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else 0
        seq, rcpts = (pseq or base_seq + 1), list(dict.fromkeys(recipients))
        key = f"verdict:{pool}:{seq}:{curr_v}"
        note(state, key, notice_kind, pool, rcpts, _verdict_transition_message(pool, verdict), retry_unsent=True)
        if not dry_run:
            raw_notices = state.get("notices")
            notices: Mapping[str, Any] = raw_notices if isinstance(raw_notices, Mapping) else {}
            if any(f"{key}:{r}" in notices for r in rcpts):
                state["verdict_seq"] = seq_map
                seq_map[pool], pending[pool]["seq"] = max(base_seq, seq), seq
            if rcpts and all(f"{key}:{r}" in notices for r in rcpts):
                last[pool] = curr_v
                pending.pop(pool, None)
    elif not dry_run:
        last[pool] = curr_v
        pending.pop(pool, None)


def _verdict_transition_message(pool: str, verdict: Mapping[str, Any]) -> str:
    label = str(verdict.get("verdict_label") or verdict.get("verdict") or "unknown")
    kind = verdict.get("verdict")
    details: list[str] = []
    if kind == "too_slow" and isinstance(verdict.get("projected_expire_pct"), (int, float)):
        details.append(f"{round(float(verdict['projected_expire_pct']))}% would expire")
    elif kind == "too_fast" and isinstance(verdict.get("runs_out_at"), str):
        details.append(f"runs out at {verdict['runs_out_at']}")
    elif kind == "unknown" and isinstance(verdict.get("reason"), str):
        details.append(verdict["reason"].replace("_", " "))
    if isinstance(verdict.get("required_burn_pct_per_hour"), (int, float)):
        details.append(f"needs {float(verdict['required_burn_pct_per_hour']):.2f} pp/h")
    suffix = f" ({', '.join(details)})" if details else ""
    return f"Account watch: {pool} verdict changed to {label}{suffix}."


def _reset_order(pool: str, row: object) -> tuple[float, str]:
    """Stable order for forecasts and existing alerts."""
    reset = _moment(row.get("weekly_resets_at") or row.get("resets_at")) if isinstance(row, Mapping) else None
    return (reset.timestamp() if reset is not None else float("inf"), pool)


def _canonical_window_key(state: dict[str, Any], pool: str, reset_iso: str | None) -> str:
    current = _moment(reset_iso)
    if current is None:
        return reset_iso or "unknown"
    windows: dict[str, Any] = state.setdefault("windows", {})
    prior_win = windows.get(pool)
    if isinstance(prior_win, str) and _same_reset_window(prior_win, current):
        return prior_win
    prior_disp = (state.get("dispatches") or {}).get(pool)
    if isinstance(prior_disp, Mapping) and isinstance(prior_disp.get("window_resets_at"), str) and _same_reset_window(prior_disp["window_resets_at"], current):
        windows[pool] = prior_disp["window_resets_at"]
        return str(prior_disp["window_resets_at"])
    canonical = _utc(current)
    windows[pool] = canonical
    return canonical


def _send_once(state: dict[str, Any], key: str, rcpts: list[str], body: str, notify: NotifyFn, *, now: dt.datetime, dry_run: bool) -> list[str]:
    notices: dict[str, Any] = state.setdefault("notices", {})
    if key in notices:
        return []
    sent = [r for r in dict.fromkeys(rcpts) if dry_run or notify(r, body, "aw-" + hashlib.sha256(f"{key}:{r}".encode()).hexdigest()[:24])]
    if sent and not dry_run:
        notices[key] = _utc(now)
    return sent


def _entry_key(row: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def _conflicts(item: Mapping[str, Any], paths: list[str], holds: list[dict]) -> bool:
    from lu_machinery.dispatcher.checks import _paths_overlap

    return any(prior["item_id"] == item["item_id"] or (
        prior.get("repo") == item["repo"] and any(
            _paths_overlap(path, other) for path in paths for other in prior.get("owned_paths", ())
        )) for prior in holds)


def _unspawned(record: dict) -> bool:
    from lu_machinery.dispatcher import placement
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration.dispatch_admission import (
        NEVER_STARTED_LAUNCH_FIELDS,
        classify_never_started_refusal,
        is_unspawned_terminal_record,
    )

    if any(record.get(field) is not None for field in (
        "provider_started_at", "provider_exited_at", "first_output_at", "last_output_at",
    )):
        return False
    no_child = "provider_pgid" in record and record["provider_pgid"] is None
    # A peer never has a local provider group, even after remote launch.
    if (no_child and record.get("server") == "main" and record.get("status") in ("cancelled", "timeout", "crashed")
            and record.get("usage") in (None, {"claude_usage_unknown_reason": "interrupted_before_usage_collection"})):
        return True
    if record.get("usage") is not None:
        return False
    if (record.get("status") == "crashed" and record.get("returncode_reason") == "spawn_process_missing"
            and all(record.get(key) is None for key in NEVER_STARTED_LAUNCH_FIELDS)):
        return True
    server = record.get("server")
    if (no_child and isinstance(server, str) and server != placement.MAIN
            and record.get("status") in ("failed", "cancelled", "crashed", "timeout")
            and not record.get("never_started_reason")):
        task = record["task_id"]
        return placement.refused_before_launch(store.record_path(task).parent, task, record["run_nonce"], server)
    # A supervisor can refuse before Popen. The worker explicitly records a null
    # provider group in that case. Its absence on an ambiguous launch proves nothing.
    return (is_unspawned_terminal_record(record) or classify_never_started_refusal(record)[0]
            or (record.get("status") in ("failed", "rate_limited")
                and record.get("never_started_reason") in tuple(StartRefusal)
                and no_child))


def _permanent_refusal(record: Mapping[str, Any] | None, lines: list[str]) -> str | None:
    """The reason when this refusal names the job itself, else None. An unknown cause is retried."""
    from lu_machinery.dispatcher.types import StartRefusal

    if record is not None:
        bucket = record.get("never_started_reason")
        reason = str(record.get("error") or bucket)
    else:
        bucket = StartRefusal.ELIGIBILITY
        cause = next((line for line in reversed(lines) if line.startswith("dispatcher: ")), "")
        reason = store._format_refusal_error(bucket, cause.removeprefix("dispatcher: "))
    if bucket == StartRefusal.BOUNDARY or (bucket == StartRefusal.ELIGIBILITY and _PERMANENT_REFUSAL_RE.search(reason)):
        return reason
    return None


def _launch_result(attempt: dict, reply: tuple[int, str] | None, queue: list[dict]) -> str:
    """Only the dispatcher can prove launch or refusal. A CLI exit or a missing file cannot."""
    task = attempt["task_id"]
    code, output = reply or (None, "")
    lines = output.splitlines()
    if len(lines) >= 2 and lines[0] == task and re.fullmatch(r"[a-f0-9]{32}", lines[1]):
        attempt["run_nonce"] = lines[1]
    try:
        record = store.read(task, attempt.get("run_nonce"), missing_ok=True)
        if record is None:
            proven = bool(code) and f"worklist_refused {task}" in lines
            found: list[dict] = []
            # A pre-hold refusal is filed under its own ID. Recover a lost reply only from
            # positive evidence for this unique request, never from time elapsed or absence.
            if proven or ((reply is None or code) and "run_nonce" not in attempt):
                try:
                    found = store.list_tasks(
                        statuses=frozenset({"failed"}), include_archive=True,
                        match_metadata=lambda *fields: fields[-1] >= attempt["dispatched_at"][:10],
                        match_record=lambda r: r.get("requested_task_id") == task and _unspawned(r),
                    )
                except (OSError, ValueError):
                    if not proven:
                        raise
            if not (proven or found):
                return "pending"
            attempt["refusal"] = _permanent_refusal(found[0] if found else None, lines)
            return "refused"
    except (OSError, ValueError):
        return "pending"
    nonce = record.get("run_nonce")
    if (record.get("task_id") != task or not isinstance(nonce, str) or not re.fullmatch(r"[a-f0-9]{32}", nonce)
            or attempt.get("run_nonce", nonce) != nonce):
        return "pending"
    attempt["run_nonce"] = nonce
    if _unspawned(record):
        attempt["refusal"] = _permanent_refusal(record, lines)
        return "refused"
    started = _moment(record.get("provider_started_at"))
    if started is None:
        return "pending"
    if "entry_key" not in attempt:
        # Older receipts cover readers only. Never remove a replacement queued
        # under the same ID after this attempt or with a different brief.
        attempted = _moment(attempt["dispatched_at"])
        attempt.update(entry_key=None, owner_coordinator="claude-cto")
        for row in queue:
            created = _moment(row.get("created_at"))
            if (created and attempted and created <= attempted and row.get("mode", "read-only") == "read-only"
                    and row.get("item_id") == attempt["item_id"] and row.get("issue_ref") == attempt["issue_ref"]
                    and row.get("repo") == record.get("repo") and row.get("brief_sha256") == record.get("prompt_sha256")):
                attempt.update(entry_key=_entry_key(row), owner_coordinator=row["owner_coordinator"])
                break
    server = record.get("server")
    proof = record.get("admission" if server == "main" else "placement")
    proof = proof if isinstance(proof, dict) else {}
    attempt.update(server=server, dispatched_at=_utc(started), load_per_cpu=proof.get("load_per_cpu"),
                   max_load_per_cpu=proof.get("max_load_per_cpu"))
    return "dispatched"


def _settle(state_dir: Path, state: dict, slot: str, queue: list[dict], reply: tuple[int, str] | None = None) -> str:
    """Commit the count and a removal intent together, then replay removal by exact queue row."""
    attempt = state["dispatches"][slot]
    if attempt["status"] != "dispatched":
        nonce = attempt.get("run_nonce")
        result = _launch_result(attempt, reply, queue)
        if result == "refused":
            del state["dispatches"][slot]
            reason, entry = attempt.pop("refusal", None), attempt.get("entry_key")
            if reason and entry:
                pool = attempt.get("pool", slot)
                state.setdefault("permanent_refusals", {})[f"{pool}:{entry}"] = {
                    "pool": pool, "entry_key": entry, "reason": reason, "refused_at": attempt["dispatched_at"],
                    **{key: attempt[key] for key in ("item_id", "issue_ref", "task_id", "window_resets_at")}}
        elif result == "dispatched":
            attempt.update(status="dispatched", queue_pending=True)
            pool = attempt.get("pool", slot)
            totals = state.setdefault("totals", {})
            totals[pool] = totals.get(pool, 0) + 1
        elif reply and reply[0] == 124:
            attempt["status"] = "timeout_uncertain"
        elif attempt.get("run_nonce") == nonce:
            return result  # No new evidence to persist for this outstanding request.
        _write_json(state_dir, "account_watch_state.json", state)
        if result != "dispatched":
            return result
    if attempt.get("queue_pending"):
        kept = [row for row in queue if _entry_key(row) != attempt["entry_key"]]
        if len(kept) != len(queue):
            _write_json(state_dir, "account_watch_queue.json", {"schema_version": QUEUE_SCHEMA, "items": kept})
            queue[:] = kept
        del attempt["queue_pending"]
        _write_json(state_dir, "account_watch_state.json", state)
    return "dispatched"


def tick(
    *, budget: Mapping[str, Any] | None = None, base_url: str = "http://127.0.0.1:8765",
    config: Mapping[str, Any] | None = None, config_path: Path | None = None,
    history_path: Path | None = None, state_dir: Path | None = None, now: dt.datetime | None = None,
    dry_run: bool = False, dispatch_fn: DispatchFn | None = None, notify_fn: NotifyFn | None = None,
    coordinators: list[str] | None = None, python_bin: str | None = None,
) -> dict[str, Any]:
    """Run one account-watch evaluation cycle on cached readings."""
    began = time.monotonic()
    now, resolved_state = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC), state_dir or default_state_dir()
    dispatch, py = dispatch_fn or _default_dispatch, python_bin or sys.executable

    def notify(recipient: str, body: str, key: str) -> bool:
        return (time.monotonic() - began <= TICK_BUDGET_S - NOTICE_TIMEOUT_S
                and (notify_fn or _default_notify)(recipient, body, key))

    env_coords = [c.strip() for c in os.environ.get("LU_ACCOUNT_WATCH_COORDINATORS", "").split(",") if c.strip()]
    coord_recipients = list(coordinators) if coordinators else (env_coords or ["claude-cto"])
    if config is None:
        try:
            config = subscriptions.read_pace_config(config_path)
        except subscriptions.PaceConfigError:
            config = None
    watch_cfg = (config or {}).get("account_watch")
    enabled = isinstance(watch_cfg, Mapping) and watch_cfg.get("enabled") is True and config is not None
    budget = fetch_cached_budget(base_url) if budget is None else budget
    # The forecast's burn is the only reader of the samples. One hour more than it needs, for overlapping collections.
    samples = quota_history.load_since(history_path or quota_history.default_path(),
                                       now - dt.timedelta(hours=TRAILING_BURN_HOURS + 1.0))
    report: dict[str, Any] = {
        "evaluated_at": _utc(now), "enabled": enabled, "dry_run": dry_run, "snapshot_error": None, "pools": {},
        "credit_pools": {p: dict(zip(("auto_drain_allowed", "reason"), credit_pool_auto_drain_allowed(p, config), strict=True))
                         for p in ((config or {}).get("credit_pools") or {})},
        "dispatches": [], "notices_sent": [],
    }

    def note(state: dict[str, Any], key: str, kind: str, pool: str, rcpts: list[str], body: str, *,
             retry_unsent: bool = False) -> None:
        # A partial delivery must not suppress the other recipient on the next tick.
        groups = [(f"{key}:{r}", [r]) for r in dict.fromkeys(rcpts)] if retry_unsent else [(key, rcpts)]
        sent = []
        for notice_key, recipients in groups:
            sent.extend(_send_once(state, notice_key, recipients, body, notify, now=now, dry_run=dry_run))
        if sent:
            report["notices_sent"].append({"kind": kind, "pool": pool, "recipients": sent})

    with _state_lock(resolved_state):
        try:
            state = _read_json(resolved_state, "account_watch_state.json",
                               {"schema_version": STATE_SCHEMA, "notices": {}, "dispatches": {}, "totals": {}, "last_forecasts": {}}, strict=True)
        except AccountWatchError:
            report["snapshot_error"] = "state_corrupt"
            if not dry_run and notify("claude-cto", "Account watch: state file is corrupt; automatic starts paused.",
                                      "aw-" + hashlib.sha256(f"state-corrupt:{now:%Y-%m-%d}".encode()).hexdigest()[:24]):
                report["notices_sent"].append({"kind": "stale_reading", "pool": "state", "recipients": ["claude-cto"]})
            return report

        queue = load_queue(resolved_state)

        def started(pool: str, attempt: dict, *, recovered: bool = False) -> None:
            task = attempt["task_id"]
            note(state, f"start:{pool}:{task}", "auto_start", pool, ["claude-cto", attempt["owner_coordinator"]],
                 f"Account watch: started {task} (item {attempt['item_id']}, {attempt['issue_ref']}) on {pool}.")
            events = report.setdefault("reconciled", []) if recovered else report["dispatches"]
            events.append({"pool": pool, "task_id": task, "item_id": attempt["item_id"]})

        cto = ["claude-cto"]
        holds = []
        busy_pools = set()
        refused = set()
        dispatches = state.setdefault("dispatches", {})
        for slot, prior in list(dispatches.items()):
            pool = prior.get("pool", slot)
            if not dry_run:
                pending = prior["status"] != "dispatched"
                result = _settle(resolved_state, state, slot, queue)
                if result == "refused":
                    # A late supervisor refusal must not keep reclaiming this
                    # account ahead of the rest of the list on every tick.
                    if "run_nonce" in prior:
                        refused.add(prior["item_id"])
                    continue
                if pending and result == "dispatched":
                    started(pool, prior, recovered=True)
            if not _prior_start_may_run(prior, now):
                if slot != pool:  # A late confirmed start has finished its normal hold.
                    del dispatches[slot]
                continue
            holds.append(prior)
            attempted = _moment(prior.get("dispatched_at"))
            if (prior["status"] != "launching" or attempted is None
                    or (now - attempted).total_seconds() <= DISPATCH_TIMEOUT_S):
                busy_pools.add(pool)
                continue

            # Keep the item and all effective paths reserved. A new start on this
            # pool must not overwrite the request we still need to reconcile.
            task = prior["task_id"]
            if slot == pool:
                prior["pool"] = pool
                dispatches[task] = dispatches.pop(slot)
            owner = prior.get("owner_coordinator")
            if not owner:  # Pre-intake readers only recorded the item and issue.
                owner = next((row.get("owner_coordinator") for row in queue
                              if row.get("item_id") == prior["item_id"] and row.get("issue_ref") == prior["issue_ref"]
                              and row.get("mode", "read-only") == "read-only"
                              and (created := _moment(row.get("created_at"))) and created <= attempted), None)
            note(state, f"overdue:{task}", "dispatch_failed", pool, [*cto, owner] if owner else cto,
                 f"Account watch: start of {task} (item {prior['item_id']}, {prior['issue_ref']}) on {pool} "
                 "is unconfirmed. Check account-watch status and the dispatcher record for this task and run nonce. "
                 "Do not resubmit the job while its start is uncertain.", retry_unsent=True)

        stale_err = "budget_unavailable" if not isinstance(budget, Mapping) else _snapshot_stale(budget, now)
        if stale_err is not None:
            report["snapshot_error"] = stale_err
            note(state, f"snapshot:{stale_err}:{now:%Y-%m-%d}", "stale_reading", "snapshot", ["claude-cto"],
                 f"Account watch: cached routing budget unavailable or stale ({stale_err}); automatic starts paused.")
            if not dry_run:
                _write_json(resolved_state, "account_watch_state.json", state)
            return report
        for key in [k for k in state.get("notices", {}) if k.startswith("snapshot:")]:
            state["notices"].pop(key, None)
        assert isinstance(budget, Mapping)
        if not isinstance(pools_map := budget.get("pools"), Mapping):
            report["snapshot_error"] = "pools_missing"
            if not dry_run:
                _write_json(resolved_state, "account_watch_state.json", state)
            return report

        if enabled and config and config.get("pacing") and not dry_run:
            from lu_machinery.common.task_store_paths import tasks_dir
            from lu_machinery.dispatcher.allowance_pacing import observe

            try:
                for pool, nonce, task in observe(tasks_dir(), budget, now, config):
                    note(state, f"pace:{pool}:{nonce}", "pacing_handoff", pool, [task],
                         f"Account watch: {pool} may exhaust before reset. Save a handoff now.")
            except (OSError, ValueError, RuntimeError, OverflowError):
                report["snapshot_error"] = "pacing_ledger_fault"
                note(state, f"ledger:{now:%Y-%m-%d}", "ledger_fault", "snapshot", ["claude-cto"],
                     "Account watch: pacing ledger unavailable. Check admission before launching more work.")

        watch_only = subscriptions.watch_only_pools()
        sub_cfg, last_forecasts = (config or {}).get("subscription_pools") or {}, {}
        hold_s = _verdict_hold_seconds(config)
        verdicts = pool_pace.pool_verdicts(pools_map, now)
        eligible: dict[str, float] = {}
        today = f"{now:%Y-%m-%d}"
        for key in [k for k in state.get("notices", {}) if k.startswith("overspend:") and not k.endswith(today)]:
            state["notices"].pop(key, None)
        for pool in sorted(pools_map, key=lambda name: _reset_order(name, pools_map[name])):
            if not isinstance(row := pools_map[pool], Mapping):
                continue
            fc = forecast_pool(pool, row, sub_cfg.get(pool), samples, now=now)
            v = verdicts.get(pool)
            if v is not None:
                fc.update(
                    verdict=v["verdict"],
                    verdict_label=v["verdict_label"],
                    projected_expire_pct=v["projected_expire_pct"],
                    full_speed=v["full_speed"],
                )
            if fc["projected_left_pct"] is not None:
                last_forecasts[pool] = fc["projected_left_pct"]
            if pool in watch_only:
                if (ends := early_end(row)) is not None:
                    name = next(name for name, pool_id in subscriptions.POOL_IDS.items() if pool_id == pool)
                    key = _canonical_window_key(state, pool, row.get("weekly_resets_at"))
                    note(state, f"early_end:{pool}:{key}", "early_end", pool, cto,
                         f"Account watch: {name}: {ends}. The reset is at {key}.")
                report["pools"][pool] = {**fc, "action": "watch_only", "reason": "no_work_runs_here"}
                continue
            if v is not None and hold_s is not None and fc["guard_reason"] != "stale_or_unknown":
                _observe_verdict(state, pool, v, now, hold_s, coord_recipients, note, dry_run=dry_run)
            if fc["guard_reason"] == "stale_or_unknown":
                note(state, f"stale:{pool}:{now:%Y-%m-%d}", "stale_reading", pool, ["claude-cto"],
                     f"Account watch: {pool} reading is stale or unknown; automatic starts paused for this pool.")
                report["pools"][pool] = {**fc, "action": "blocked_stale", "reason": "stale_or_unknown"}
                continue
            for key in [k for k in state.get("notices", {}) if k.startswith(f"stale:{pool}:")]:
                state["notices"].pop(key, None)
            burn_row = row.get("measured_burn")
            alert = burn_alert(burn_row, fc, now=now)
            consumers = top_consumers_text(burn_row)
            if alert is not None and alert[0] == "overspend":
                # At most one a day per pool while it lasts; Fleet Comms refuses a second message under the same key.
                note(state, f"overspend:{pool}:{today}", "overspend", pool, cto,
                     f"Account watch: {pool} {alert[1]} {consumers}")
            if fc["guard_reason"] is not None:
                report["pools"][pool] = {**fc, "action": "blocked_guard", "reason": fc["guard_reason"]}
                continue

            reset_key = _canonical_window_key(state, pool, fc["window_resets_at"])
            reset_moment = _moment(fc["window_resets_at"])
            hours, projected, spendable = float(fc["hours_to_target"]), float(fc["projected_left_pct"]), float(fc["spendable_pct"])
            if hours <= WARN_HOURS and projected >= WARN_PROJECTED_LEFT_PCT:
                note(state, f"warn48:{pool}:{reset_key}", "warn_48h", pool, ["claude-cto"],
                     f"Account watch: {pool} is projected to leave {projected:.1f}% unspent in {hours:.1f}h (target {fc['target_at']}). {consumers}")
            elif alert is not None and alert[0] == "waste":
                note(state, f"waste:{pool}:{reset_key}", "waste", pool, ["claude-cto"],
                     f"Account watch: {pool} {alert[1]} {consumers}")
            per_worker = 2.0 if pool.startswith("codex") else 1.5
            # Starts are timed to the reset itself: the target may be an earlier plan or pace moment, where nothing is lost.
            if reset_moment is not None:
                hours = (reset_moment - now).total_seconds() / 3600.0
                projected = max(0.0, spendable - float(fc["effective_burn_pct_per_hour"]) * hours)
            left_at_reset, short_only = projected + MIN_FLOOR_PCT, hours <= FINAL_WINDOW_HOURS
            keep_pct = STOP_LEFT_PCT if short_only else TARGET_LEFT_PCT
            fc["final_day"] = hours <= FINAL_DAY_HOURS
            if not fc["final_day"]:
                # Ordinary work spends available allowance. Only the end-of-window drain
                # depends on the forecast of what will otherwise expire.
                left_at_reset, keep_pct = spendable, 0.0
            if not enabled:
                skip: tuple[str, str] | None = ("disabled", "account_watch_disabled")
            elif hours <= STOP_MINUTES / 60.0:
                skip = ("stop_window", "within_20m_stop_window")
            elif report["snapshot_error"] or row.get("spend_allowed") is False:
                skip = ("blocked_guard", report["snapshot_error"] or "spend_disallowed")
            elif row.get("spend_down") and not pool_pace.funded(row):
                skip = ("blocked_guard", "credit_unavailable")
            elif left_at_reset > keep_pct:
                skip = None
            else:
                skip = ("observe", "within_pace")
            if skip is None:
                if fc["session_used_pct"] is not None and fc["session_used_pct"] >= MAX_SESSION_USED_PCT:
                    skip = ("blocked_guard", "session_near_cap")
                elif fc["in_flight"] is None or fc["in_flight"] < 0:
                    skip = ("blocked_guard", "in_flight_unknown")
                elif fc["final_day"] and fc["in_flight"] * per_worker * hours >= spendable:
                    skip = ("covered", "covered_by_in_flight")
                elif pool in busy_pools:
                    skip = ("already_dispatched", "one_worker_per_pool")
            if skip is not None:
                report["pools"][pool] = {**fc, "action": skip[0], "reason": skip[1]}
                continue

            # The job must end before the stop window, and its own use must leave more than ``keep_pct`` and the reserve.
            # Rounded, so float drift cannot admit a job that would land exactly on the limit.
            available_s = round(min(hours * 3600.0 - STOP_MINUTES * 60.0, (left_at_reset - keep_pct) / per_worker * 3600.0), 3)
            eligible[pool] = available_s
            report["pools"][pool] = {**fc, "action": "observe", "reason": "no_eligible_standby_job"}

        # Rank accounts only *within* an entry. Use the same signed pace and reset tie-breaks as dispatch.
        def rank(pool: str, behind: set[str], buckets: dict[str, int], all_fast: bool,
                 eff: dict[str, tuple[bool, float | None, dt.datetime | None, float | None]],
                 use_eff_fs: bool) -> tuple:
            fc = report["pools"][pool]
            full_speed, deficit, reset, room = eff[pool]
            meter_reset = _moment(fc["window_resets_at"])
            return pool_pace.rank_key(
                full_speed if use_eff_fs else fc["final_day"],
                deficit if deficit is not None else (_number(pools_map[pool].get("pace_deficit_pct_per_hour")) or 0.0),
                reset if reset is not None else meter_reset,
                room if room is not None else fc["remaining_pct"],
                reserved=pool_pace.is_review_reserved(pool, pools_map[pool]),
                too_fast=pool in behind,
                reset_bucket=buckets.get(pool),
                all_too_fast=all_fast,
            )

        # A refusal ends with its allowance window, or when the entry leaves the list.
        queued = {_entry_key(raw) for raw in queue}
        refusals = state["permanent_refusals"] = {
            key: refusal for key, refusal in state.get("permanent_refusals", {}).items()
            if refusal["entry_key"] in queued and refusal["window_resets_at"] == state.get("windows", {}).get(refusal["pool"])
            and (_moment(refusal["window_resets_at"]) or now) > now}

        starts = 0
        for raw in queue.copy():
            if starts >= 2 or not eligible or time.monotonic() - began > TICK_BUDGET_S - DISPATCH_TIMEOUT_S:
                break
            try:
                item = validate_queue_item(raw, legacy=True)
            except AccountWatchError:
                continue
            paths, _ = scope.with_generated_outputs(item.get("owned_paths", ()), item["repo"])
            if item["item_id"] in refused or _conflicts(item, paths, holds):
                continue
            pools = [pool for pool in eligible
                     if pool_matches_item(pool, item) and f"{pool}:{_entry_key(raw)}" not in refusals]
            eff = {
                p: pool_pace.effective_rank_inputs(
                    pools_map[p], now, has_fallback=bool(verdicts[p].get("has_fallback")), verdict=verdicts[p])
                for p in pools
            }
            behind = pool_pace.giving_way({
                p: (verdicts[p]["verdict"], eff[p][3] if eff[p][3] is not None else report["pools"][p]["remaining_pct"])
                for p in pools})
            buckets = pool_pace.reset_buckets({
                p: eff[p][2] if eff[p][2] is not None else _moment(report["pools"][p]["window_resets_at"])
                for p in pools})
            non_reserved = [p for p in pools if not pool_pace.is_review_reserved(p, pools_map[p])]
            all_fast = len(non_reserved) >= 2 and all(verdicts[p]["verdict"] == "too_fast" for p in non_reserved)
            use_eff_fs = any(
                pools_map[p].get("announced_reset_at") is not None or pools_map[p].get("outside_points") is not None
                for p in pools
            )
            for pool in sorted(pools, key=lambda name: rank(name, behind, buckets, all_fast, eff, use_eff_fs)):
                fc = report["pools"][pool]
                elapsed = time.monotonic() - began
                at = now + dt.timedelta(seconds=elapsed)
                reset, expiry = _moment(fc["window_resets_at"]), _moment(item["expires_at"])
                if reset is None or expiry is None:
                    continue
                duration = item["max_duration_s"]
                left = (reset - at).total_seconds()
                if (elapsed > TICK_BUDGET_S - DISPATCH_TIMEOUT_S or _snapshot_stale(budget, at)
                        or expiry <= at or duration >= min(eligible[pool], left - STOP_MINUTES * 60)
                        or (left <= FINAL_WINDOW_HOURS * 3600 and duration > FINAL_MAX_DURATION_S)):
                    continue
                task_id = f"aw-{uuid.uuid4().hex}"
                cmd = _build_dispatch_command(pool, item, task_id, py)
                reset_key = state["windows"][pool]
                attempt = dict(task_id=task_id, item_id=item["item_id"], entry_key=_entry_key(raw),
                               repo=item["repo"], owned_paths=paths, issue_ref=item["issue_ref"],
                               owner_coordinator=item["owner_coordinator"], window_resets_at=reset_key,
                               status="launching", dispatched_at=at.isoformat(), max_duration_s=duration)
                if dry_run:
                    fc.update(action="would_dispatch", reason=item["item_id"])
                    report["dispatches"].append({"pool": pool, "task_id": task_id, "item_id": item["item_id"], "cmd": cmd})
                else:
                    state["dispatches"][pool] = attempt
                    _write_json(resolved_state, "account_watch_state.json", state)
                    reply = dispatch(cmd)
                    result = _settle(resolved_state, state, pool, queue, reply)
                    if result == "dispatched":
                        started(pool, attempt)
                        fc.update(action="dispatched", reason=task_id)
                    elif reply[0] or result == "refused":
                        timeout = reply[0] == 124 and result == "pending"
                        action = "dispatch_timeout" if timeout else "dispatch_failed"
                        detail = "timed out" if timeout else f"failed (exit {reply[0]})" if reply[0] else "was refused"
                        if f"{pool}:{attempt['entry_key']}" not in refusals:  # that notice names the reason, below
                            note(state, f"fail:{pool}:{reset_key}:{item['item_id']}", "dispatch_failed", pool, ["claude-cto"],
                                 f"Account watch: launch of {task_id} ({item['issue_ref']}) on {pool} {detail} ({result}).")
                        fc.update(action=action, reason=result)
                    else:
                        fc.update(action="already_dispatched", reason="awaiting_provider")
                    if result == "refused":
                        continue
                starts += 1
                holds.append(attempt)
                del eligible[pool]
                break

        # Sent from the record, so a notice that could not be delivered is tried again on the next tick.
        for key, refusal in refusals.items():
            pool, until = refusal["pool"], refusal["window_resets_at"]
            note(state, f"refused:{key}:{until}", "dispatch_failed", pool, cto,
                 f"Account watch: item {refusal['item_id']} ({refusal['issue_ref']}) was refused on {pool} and is passed "
                 f"over there until {until}: {refusal['reason']}. To try it sooner, repair the cause, then remove "
                 "and enqueue the item again.")

        for pool in eligible:
            fc = report["pools"][pool]
            if (starts >= 2 or fc["action"] != "observe" or not fc["final_day"]
                    or time.monotonic() - began > TICK_BUDGET_S - DISPATCH_TIMEOUT_S):
                continue
            owners = [i["owner_coordinator"] for i in queue if pool_matches_item(pool, i) and isinstance(i.get("owner_coordinator"), str)]
            note(state, f"empty:{pool}:{state['windows'][pool]}", "queue_empty_expiring_allowance", pool,
                 [*coord_recipients, *owners, "claude-cto"],
                 f"Account watch: {pool} has expiring allowance, but the standby queue has no eligible job.")
            fc.update(action="queue_empty")
        if not dry_run:
            state["last_forecasts"] = last_forecasts
            _write_json(resolved_state, "account_watch_state.json", state)
    return report


def prometheus_metrics(state_dir: Path | None = None, *, now: dt.datetime | None = None) -> list[Any]:
    from prometheus_client.core import GaugeMetricFamily

    resolved, now = state_dir or default_state_dir(), (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    state, queue = _read_json(resolved, "account_watch_state.json", {}), load_queue(resolved)
    projected = GaugeMetricFamily("monitor_account_watch_projected_left_pct", "Forecasted spendable percent left at target.", labels=("pool",))
    depth = GaugeMetricFamily("monitor_account_watch_queue_depth", "Active standby jobs matching each subscription pool.", labels=("pool",))
    dispatched = GaugeMetricFamily("monitor_account_watch_auto_dispatched_total", "Cumulative jobs started per pool.", labels=("pool",))
    for pool, val in sorted((state.get("last_forecasts") or {}).items()):
        if isinstance(pool, str) and (num := _number(val)) is not None:
            projected.add_metric((pool,), num)
    active = [i for i in queue if (exp := _moment(i.get("expires_at"))) is not None and exp > now]
    for pool in sorted(POOL_HISTORY_SLOT):
        depth.add_metric((pool,), float(sum(1 for i in active if pool_matches_item(pool, i))))
    for pool, val in sorted((state.get("totals") or {}).items()):
        if isinstance(pool, str) and (num := _number(val)) is not None:
            dispatched.add_metric((pool,), num)
    return [projected, depth, dispatched]


def _parser() -> argparse.ArgumentParser:
    entry = f"-m {__spec__.name}" if __spec__ is not None else os.fspath(__file__)
    parser = argparse.ArgumentParser(
        prog=f"python {entry}", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Prepare future work and monitor subscription allowance. Only the timer starts queued jobs.",
        epilog=f"Examples:\n  .venv/bin/python {entry} enqueue --help\n  .venv/bin/python {entry} list --json\n"
               "Outputs: queue JSON, timer state and notices.\nExit codes: 0 success, 1 refusal, 2 usage error.\n"
               "Related: docs/runbooks/account-watch.md",
    )
    parser.add_argument("--state-dir", type=Path, help=f"state directory (default: ${STATE_DIR_ENV})")
    sub = parser.add_subparsers(dest="command", required=True)
    tk = sub.add_parser("tick", help="evaluate cached readings and act once (timer entrypoint)")
    tk.add_argument("--monitor-url", default=os.environ.get("DELEGATE_MONITOR_API", "http://127.0.0.1:8765"),
                    help="Monitor base URL (default: DELEGATE_MONITOR_API or loopback)")
    tk.add_argument("--config", type=Path, help="pace settings (default: pool_pace.yaml)")
    tk.add_argument("--history-file", type=Path, help="quota history JSONL (default: configured history)")
    tk.add_argument("--dry-run", action="store_true", help="preview without starts or notices (default: off)")
    enq = sub.add_parser("enqueue", help="dry-run and append a future job",
                         description="Validate one brief and append it in coordinator order.")
    for flag, help_text in {
        "item-id": "unique queue ID, e.g. audit-01", "repo": "fleet repository key, e.g. machinery",
        "model": "exact model ID from model_catalog.yaml for this agent", "brief-path": "absolute path to the UTF-8 brief",
        "owner-coordinator": "coordinator ID, e.g. claude-cto", "issue-ref": "open issue, #N or owner/repo#N",
        "expires-at": "future ISO timestamp with offset", "job-kind": "job_routing.yaml job, e.g. everyday_code",
    }.items():
        enq.add_argument(f"--{flag}", required=True, help=help_text)
    enq.add_argument("--agent", required=True, choices=sorted(_ALLOWED_AGENTS), help="subscription provider")
    enq.add_argument("--mode", required=True, choices=("read-only", "workspace-write"), help="dispatch mode")
    enq.add_argument("--track", required=True, choices=_TRACKS, help="work track")
    enq.add_argument("--owned-path", action="append", default=[], help="literal repo-relative path, repeat for writers only")
    enq.add_argument("--brief-sha256", help="expected lowercase SHA-256 (default: hash the file)")
    enq.add_argument("--max-duration-s", type=int, required=True, help=f"hard timeout, {MIN_DURATION_S} to {MAX_DURATION_S} seconds")
    for command in (tk, sub.add_parser("list", help="list work in queue order")):
        command.add_argument("--json", action="store_true", help="emit JSON (default: text)")
    sub.add_parser("remove", help="remove a job").add_argument("--item-id", required=True, help="queued ID")
    sub.add_parser("status", help="show state and queue depth").add_argument("--json", action="store_true", help="emit JSON (default)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args, state_dir = _parser().parse_args(argv), None
    state_dir = args.state_dir or default_state_dir()
    if args.command == "enqueue":
        try:
            item = enqueue_item(state_dir, {
                "item_id": args.item_id, "repo": args.repo, "agent": args.agent, "model": args.model,
                "brief_path": args.brief_path,
                "brief_sha256": sha256_file(Path(args.brief_path)) if args.brief_sha256 is None else args.brief_sha256,
                "mode": args.mode, "job_kind": args.job_kind, "track": args.track, "owned_paths": args.owned_path,
                "owner_coordinator": args.owner_coordinator, "issue_ref": args.issue_ref,
                "max_duration_s": args.max_duration_s, "expires_at": args.expires_at,
            })
        except AccountWatchError as exc:
            print(f"account-watch: enqueue refused ({exc})", file=sys.stderr)
            return 1
        print(json.dumps(item, indent=2, sort_keys=True))
        return 0
    if args.command == "list":
        items = load_queue(state_dir)
        print(json.dumps(items, indent=2, sort_keys=True) if args.json else "\n".join(
            f"{i.get('item_id')}\t{i.get('agent')}/{i.get('model')}\t{i.get('issue_ref')}\texpires={i.get('expires_at')}" for i in items
        ))
        return 0
    if args.command == "remove":
        if not remove_item(state_dir, args.item_id):
            print(f"account-watch: item not found ({args.item_id})", file=sys.stderr)
            return 1
        print(f"account-watch: removed {args.item_id}")
        return 0
    if args.command == "status":
        state, cfg = _read_json(state_dir, "account_watch_state.json", {}), subscriptions.pace_config_or_none()
        print(json.dumps({
            "enabled": bool(((cfg or {}).get("account_watch") or {}).get("enabled", False)),
            "queue_items": len(load_queue(state_dir)), "dispatches": state.get("dispatches") or {},
            "permanent_refusals": list((state.get("permanent_refusals") or {}).values()),
            "totals": state.get("totals") or {}, "last_forecasts": state.get("last_forecasts") or {},
        }, indent=2, sort_keys=True))
        return 0
    report = tick(base_url=args.monitor_url, config_path=args.config, history_path=args.history_file, state_dir=state_dir, dry_run=args.dry_run)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else (
        f"account-watch: enabled={report['enabled']} dispatches={len(report['dispatches'])} "
        f"notices={len(report['notices_sent'])} error={report['snapshot_error'] or 'none'}"
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
