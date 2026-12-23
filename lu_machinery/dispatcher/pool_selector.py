"""Shadow funding selection. Nothing here changes a launch or consumes a reset.

Private ``budget_pools.json`` has ``version``, ``max_age_s``,
``claude_active_pool`` and ``pools``. Each pool has a private ``key``, ``agent``,
``kind`` (subscription/api/reset/held), ``source`` (a key in budget_sources),
``required_windows``, ``authorized`` and ``binding_verified``. Optional fields
are ``provider``, ``models``, ``held`` and ``protects_held``. Subscription pools
require explicit protection against drawing held credits. Policy and account
assertions belong in host config, never in the repository.
``account`` binds an API pool to its actual dispatch account. ``cleared_at``
is an optional UTC timestamp of an operator note clearing an exhaustion report.
Optional grant metadata is ``amount``, ``granted_at`` and ``expires_at``.
``last_operator_reading`` and ``last_operator_reading_at`` describe a remaining
balance, with ``currency`` and ``operator_reading_confirmed``. Unconfirmed
readings and date-only expiries are display evidence, never selectable capacity.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Any, Literal, TypeGuard

from lu_machinery import config
from lu_machinery.common import json_depth, user_config
from lu_machinery.common.jsonl import jsonl_lines


@dataclass(frozen=True)
class Route:
    agent: str
    model: str
    provider: str | None = None


@dataclass(frozen=True)
class Task:
    headless: bool = False


@dataclass(frozen=True)
class Window:
    name: str
    left: float | None
    ends_at: datetime | None
    unit: str = "%"


@dataclass(frozen=True)
class Meter:
    observed_at: datetime | None
    windows: tuple[Window, ...]
    status: str = "unknown"


@dataclass(frozen=True)
class Pool:
    key: str
    agent: str
    kind: Literal["subscription", "api", "reset", "held"]
    source: str
    required_windows: tuple[str, ...]
    authorized: bool = False
    binding_verified: bool = False
    protects_held: bool = False
    held: bool = False
    provider: str | None = None
    models: tuple[str, ...] = ()
    check_command: str = ""
    account: str | None = None
    cleared_at: str | None = None
    amount: float | None = None
    granted_at: str | None = None
    expires_at: str | None = None
    last_operator_reading: float | None = None
    last_operator_reading_at: str | None = None
    operator_reading_confirmed: bool = False
    currency: str = "USD"


@dataclass(frozen=True)
class Policy:
    version: str
    pools: tuple[Pool, ...]
    max_age_s: float = 720
    claude_active_pool: str | None = None


@dataclass(frozen=True)
class Rejected:
    pool: str
    reason: str


@dataclass(frozen=True)
class Selected:
    pool: str
    reasons: tuple[str, ...]
    rejected: tuple[Rejected, ...]


@dataclass(frozen=True)
class Refused:
    reasons: tuple[str, ...]
    rejected: tuple[Rejected, ...]


@dataclass(frozen=True)
class ResetRequired:
    pool: str
    reasons: tuple[str, ...]
    rejected: tuple[Rejected, ...]


def choose_pool(route: Route, task: Task, meters: dict[str, Meter], policy: Policy,
                now: datetime) -> Selected | Refused | ResetRequired:
    """Choose only funding, with operator orders preceding earliest lapse and key."""
    rejected: list[Rejected] = []
    eligible: list[tuple[Pool, Meter]] = []
    if not policy.version or not math.isfinite(policy.max_age_s) or policy.max_age_s <= 0:
        return Refused(("policy_not_checked",), ())
    for pool in policy.pools:
        meter = meters.get(pool.key)
        reason = None
        if (pool.agent, pool.provider) != (route.agent, route.provider) or (
            pool.models and route.model not in pool.models
        ):
            reason = "route_mismatch"
        elif pool.held or pool.kind == "held":
            reason = "held"
        elif not pool.authorized or not pool.binding_verified:
            reason = "authorization_or_binding_not_checked"
        elif task.headless and pool.kind != "api":
            reason = "headless_requires_api"
        elif pool.kind == "subscription" and not pool.protects_held:
            reason = "held_credit_protection_not_checked"
        elif meter is not None and meter.status == "pool_exhausted":
            reason = "pool_exhausted"
        elif meter is None or meter.status != "ok" or meter.observed_at is None:
            reason = "meter_not_checked"
        elif not 0 <= (now - meter.observed_at).total_seconds() < policy.max_age_s:
            reason = "meter_stale"
        else:
            windows = {w.name: w for w in meter.windows}
            if (not pool.required_windows or not set(pool.required_windows) <= windows.keys()
                    or any(w.left is None or not math.isfinite(w.left) or w.left < 0
                           or (w.unit == "%" and w.left > 100) for w in meter.windows)):
                reason = "window_not_checked"
            elif any(w.ends_at is None for w in meter.windows):
                reason = "deadline_not_checked"
            elif any(w.ends_at <= now for w in meter.windows):
                reason = "capacity_lapsed"
            elif any(w.left <= 0 for w in meter.windows):
                reason = "window_exhausted"
            elif pool.kind == "subscription" and pool.agent == "claude":
                weekly = windows.get("weekly")
                if weekly is None or weekly.unit != "%":
                    reason = "weekly_not_checked"
                elif weekly.left <= 1:
                    reason = "claude_99_percent_switch"
                elif policy.claude_active_pool is None:
                    reason = "active_account_not_checked"
        if reason:
            rejected.append(Rejected(pool.key, reason))
        else:
            eligible.append((pool, meter))
    if not eligible:
        return Refused(("no_eligible_pool",), tuple(sorted(rejected, key=lambda r: r.pool)))

    def rank(candidate):
        pool, meter = candidate
        # Resets never become launchable capacity. The operator must consume one.
        order = {"subscription": 0, "reset": 1, "api": 2}[pool.kind]
        drain = 0 if pool.key == policy.claude_active_pool else 1
        return order, drain, min(w.ends_at for w in meter.windows), pool.key

    chosen, _ = min(eligible, key=rank)
    rejected.extend(Rejected(p.key, "lower_priority") for p, _ in eligible if p.key != chosen.key)
    reasons = ["operator_order", "earliest_lapse", "deterministic_key"]
    if chosen.agent == "claude" and chosen.kind == "subscription":
        reasons.append("active_drain" if chosen.key == policy.claude_active_pool else "temporary_or_drain_switch")
    rejected.sort(key=lambda r: r.pool)
    if chosen.kind == "reset":
        return ResetRequired(chosen.key, (*reasons, "operator_reset_and_fresh_meter_required"), tuple(rejected))
    return Selected(chosen.key, tuple(reasons), tuple(rejected))


def timestamp(value) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(UTC) if result.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


def config_path() -> Path:
    return user_config.config_path("budget_pools.json")


def read_policy(path: Path | None = None) -> Policy:
    data = json_depth.loads((path or config_path()).read_text(), max_depth=512)
    pools = []
    for row in data["pools"]:
        pool = Pool(**{**row, "required_windows": tuple(row["required_windows"]),
                       "models": tuple(row.get("models", ()))})
        if (not isinstance(pool.key, str) or not pool.key or pool.kind not in {"subscription", "api", "reset", "held"}
                or not all(isinstance(v, str) for v in (pool.agent, pool.source, *pool.required_windows, *pool.models))
                or any(type(getattr(pool, name)) is not bool
                       for name in ("authorized", "binding_verified", "protects_held", "held"))
                or (pool.account is not None and not isinstance(pool.account, str))
                or (pool.cleared_at is not None and timestamp(pool.cleared_at) is None)
                or type(pool.operator_reading_confirmed) is not bool
                or not isinstance(pool.currency, str)
                or not isinstance(pool.check_command, str)
                or any(value is not None and (_number(value) is None or value < 0)
                       for value in (pool.amount, pool.last_operator_reading))):
            raise ValueError("invalid private pool policy")
        pools.append(pool)
    if len({p.key for p in pools}) != len(pools):
        raise ValueError("duplicate private pool key")
    age = data.get("max_age_s", 720)
    version = data["version"]
    active = data.get("claude_active_pool")
    if (not isinstance(version, str) or not version or isinstance(age, bool)
            or not isinstance(age, (int, float)) or not math.isfinite(age) or age <= 0
            or (active is not None and active not in {
                p.key for p in pools if p.agent == "claude" and p.kind == "subscription"})):
        raise ValueError("invalid private allocator policy")
    return Policy(version, tuple(pools), age, active)


def _monitor() -> str:
    return os.environ.get("DELEGATE_MONITOR_API", "http://127.0.0.1:8765").rstrip("/")


def _shared_budget(base: str) -> Path | None:
    """Where the dispatch processes of this server share the last answer of the Monitor at ``base``."""
    from lu_machinery import state_paths
    from lu_machinery.common.repo_root import MachineryConfigError, configured_state_root

    try:
        root = configured_state_root(os.environ)
    except MachineryConfigError:  # no state directory: every process asks Monitor itself
        return None
    name = f"routing-budget-{hashlib.sha256(base.encode()).hexdigest()[:12]}.shared.json"
    return root and state_paths.batch_state_path(name, root=root)


def _budget(raw: bytes) -> dict:
    data = json_depth.loads(raw, max_depth=512)
    if not isinstance(data, dict):
        raise ValueError("invalid budget snapshot")
    return data


def read_budget() -> dict:
    """Reuse Monitor's cache-only reading. No provider probe or refresh is started."""
    base = _monitor()
    with urllib.request.urlopen(base + "/api/state/routing-budget", timeout=2) as response:
        return _budget(response.read())


def shared_budget() -> dict:
    """:func:`read_budget`, or the answer another dispatch process got within the last launch interval (#3334).

    A start that waits for capacity runs dispatch again after each interval. Its account choice, its first check
    and its advisory records use this, so the processes of one server share one answer; the file's time dates it.
    Never let it decide alone: a pool may have closed or opened, or Monitor failed, since. A refusal of the first
    check, the reservation (``host_admission``), the closure of an AGY account's pool (``admission``) and the
    usage caps (``model_pause``, ``credit_lane``) ask Monitor themselves.
    """
    from lu_machinery.dispatcher.git import lock_until

    shared = _shared_budget(_monitor())
    if shared is None:
        return read_budget()

    def recent() -> dict | None:
        with contextlib.suppress(OSError, ValueError, RecursionError):  # none yet, or damaged: ask
            if 0 <= time.time() - shared.stat().st_mtime < config.DISPATCH_MIN_METER_LAUNCH_INTERVAL_S:
                return _budget(shared.read_bytes())
        return None

    if (data := recent()) is not None:
        return data
    with contextlib.ExitStack() as stack:
        with contextlib.suppress(OSError):  # best effort: a sandboxed reader cannot write here and asks for itself
            lock = stack.enter_context(open(shared.with_name(f"{shared.name}.lock"), "ab"))
            # One process asks for all that wait. Past Monitor's own time limit each asks for itself.
            if lock_until(lock, time.monotonic() + 2) and (data := recent()) is not None:
                return data
        data = read_budget()
        with contextlib.suppress(OSError):
            staged = shared.with_name(f".{shared.name}.{os.getpid()}")
            staged.write_text(json.dumps(data), encoding="utf-8")
            staged.replace(shared)
    return data


def _number(value) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def budget_sources(budget: dict, now: datetime) -> dict[str, Meter]:
    """Normalize only measured capacity. Fleet spend estimates are never meters."""
    result = {}
    for key, row in budget.get("claude_accounts", {}).items():
        windows = tuple(Window(name, _number(row.get(name, {}).get("left_pct")),
                               timestamp(row.get(name, {}).get("resets_at"))) for name in ("session5h", "weekly"))
        result[key] = Meter(timestamp(row.get("updated")), windows,
                            "ok" if row.get("status") == "ok" and row.get("stale") is False else "unknown")
    agents = dict(budget.get("agents", {}))
    for key, row in budget.get("codex_accounts", {}).items():
        if key in {"codex:a", "codex:b"}:
            agents[key] = row
    for key, row in budget.get("agy_accounts", {}).items():
        if key == "agy:gemini:b":  # AGY account b's own meter (agy_accounts.py); absent with one AGY account
            agents[key] = row
    for key, row in agents.items():
        if key == "claude":
            continue  # account-unattributed Claude capacity is never usable
        raw = row.get("codexbar") or {}
        windows = tuple(Window(name, _number(w.get("remaining_pct")), timestamp(w.get("resets_at")))
                        for name, w in (raw.get("windows") or {}).items()
                        if w.get("window_minutes") is not None or w.get("remaining_pct") is not None)
        age = _number(raw.get("age_s"))
        observed = timestamp(raw.get("fetched_at"))
        # Source cache age must agree with the timestamp; a newly served response is not a fresh observation.
        ok = (raw.get("freshness") == "fresh" and raw.get("stale") is False and age is not None
              and age >= 0 and observed is not None and (now - observed).total_seconds() >= age - 1)
        result[key] = Meter(observed, windows, "ok" if ok else "unknown")
        resets = raw.get("reset_credits")
        if isinstance(resets, dict):
            expiries = resets.get("expires_at")
            if isinstance(expiries, list):
                for index, expiry in enumerate(expiries):
                    result[f"{key}:reset:{index}"] = Meter(timestamp(resets.get("fetched_at")),
                        (Window("credit", 1, timestamp(expiry), "count"),), "ok" if ok else "unknown")
        balance = _number(raw.get("credit_balance"))
        if balance is not None:
            result[f"{key}:held"] = Meter(observed, (Window("credit", balance, None, "credits"),), "unknown")
    for key, row in budget.get("api_accounts", {}).items():
        left = _number(row.get("account_remaining_usd"))
        unit = "USD"
        if left is None:
            left = _number(row.get("total_balance"))
            unit = row.get("currency") or "unknown currency"
        result[f"{key}:api"] = Meter(timestamp(row.get("fetched_at")),
            (Window("balance", left, timestamp(row.get("expires_at") or row.get("limit_reset")), unit),),
            "ok" if row.get("freshness") == "fresh" and row.get("stale") is False else "unknown")
    for key in ("openai:api", "claude:api", "muse"):
        result.setdefault(key, Meter(None, ()))
    return result


def pool_meters(policy: Policy, sources: dict[str, Meter]) -> dict[str, Meter]:
    """Private operator snapshots can supplement sources without pretending to be probes."""
    meters = {}
    for pool in policy.pools:
        meter = sources.get(pool.source, Meter(None, ()))
        observed = timestamp(pool.last_operator_reading_at)
        if pool.last_operator_reading is not None and (
                meter.observed_at is None or (observed and observed > meter.observed_at)):
            meter = Meter(observed, (Window("balance", pool.last_operator_reading,
                                           timestamp(pool.expires_at), pool.currency),),
                          "ok" if pool.operator_reading_confirmed else "unconfirmed")
        meters[pool.key] = meter
    return meters


def pool_exhausted(message: str) -> bool:
    """Provider billing exhaustion, never a five-hour limit or an ordinary 429."""
    text = message.casefold()
    return ("credit balance is too low" in text or "insufficient_quota" in text
            or (re.search(r"\bbilling\b", text) is not None and re.search(r"\b429\b", text) is not None))


def is_provider_error_event(agent: object, event: object) -> TypeGuard[dict[str, Any]]:
    """Recognize provider error envelopes without inspecting assistant or tool text."""
    if not isinstance(event, dict):
        return False
    kind = event.get("type")
    return ((agent == "codex" and kind == "turn.failed")
            or (agent == "claude" and (kind == "error" or (kind == "result" and event.get("is_error") is True))))


def provider_error_events(record: dict) -> Iterator[dict[str, Any]]:
    """Yield typed provider errors from at most the last MiB of a task's stdout."""
    from lu_machinery.dispatcher.store import record_path

    agent = record.get("agent")
    if agent not in ("codex", "claude"):
        return
    limit = 1024 * 1024
    task_id = record["task_id"]
    path = record_path(task_id).parent / "logs" / f"{task_id}.stdout.log"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode):
                raise ValueError("provider_log_not_regular")
            start = max(0, info.st_size - limit)
            at_line_start = True
            if start:
                stream.seek(start - 1)
                at_line_start = stream.read(1) == b"\n"
            tail = stream.read(limit)
    except FileNotFoundError:
        return  # Tasks that never started have no provider log.
    if not at_line_start:
        tail = tail.partition(b"\n")[2]
    for line in jsonl_lines(tail.decode("utf-8", errors="replace")):
        try:
            event = json_depth.loads(line, max_depth=512)
        except (ValueError, RecursionError):
            continue
        if is_provider_error_event(agent, event):
            yield event


def _provider_exhausted(record: dict) -> bool:
    message = str(record.get("error") or "")
    # A Codex exit-status error contains untrusted stderr after the prefix.
    # Provider terminal messages and legacy errors remain eligible signals.
    if record.get("agent") == "codex" and re.match(r"codex: exited with status -?\d+(?::|$)", message):
        message = ""
    if pool_exhausted(message):
        return True
    # Existing parsers can retain only a generic failure. Inspect provider error
    # events, never assistant/tool text or a whole transcript substring search.
    try:
        for event in provider_error_events(record):
            if pool_exhausted(json.dumps({k: event.get(k) for k in
                    ("error", "errors", "result", "message", "api_error_status")})):
                return True
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return False


def apply_exhaustion(meters: dict[str, Meter], policy: Policy, records: list[dict], now: datetime) -> dict[str, Meter]:
    """Derive exhaustion from existing failed attempts; no new persistent state."""
    result = {p.key: meters.get(p.key, Meter(None, ())) for p in policy.pools}
    for record in records:
        failed_at = timestamp(record.get("finished_at"))
        if record.get("status") not in {"failed", "rate_limited"} or failed_at is None or failed_at > now:
            continue
        matching = []
        for pool in policy.pools:
            meter = result.get(pool.key)
            cleared = timestamp(pool.cleared_at)
            actual_account = record.get(f"{pool.agent}_account")
            refreshed = (meter is not None and meter.status == "ok" and meter.observed_at is not None
                         and meter.observed_at > failed_at
                         and 0 <= (now - meter.observed_at).total_seconds() < policy.max_age_s)
            if (pool.kind != "api" or meter is None
                    or refreshed or (cleared and failed_at <= cleared <= now)
                    or (pool.agent, pool.provider) != (record.get("agent"), record.get("provider"))
                    or (pool.account is not None and pool.account != actual_account)
                    or (pool.agent in {"claude", "codex"} and pool.account is None)):
                continue
            matching.append(pool)
        if matching and _provider_exhausted(record):
            for pool in matching:
                result[pool.key] = replace(result[pool.key], status="pool_exhausted")
    return result


def _exhaustion_filter(meters: dict[str, Meter], policy: Policy, now: datetime):
    """Metadata predicate matching only records that could mark an API pool exhausted."""
    api_pools = []
    for pool in policy.pools:
        if pool.kind != "api":
            continue
        if pool.agent in {"claude", "codex"} and pool.account is None:
            continue
        meter = meters.get(pool.key)
        if meter is None:
            continue
        api_pools.append((pool, meter, timestamp(pool.cleared_at)))

    def match(
        status: str, agent: str, provider: str, claude_account: str, codex_account: str, finished_at: str,
    ) -> bool:
        if not api_pools or status not in {"failed", "rate_limited"}:
            return False
        failed_at = timestamp(finished_at)
        if failed_at is None or failed_at > now:
            return False
        rec_provider = provider or None
        for pool, meter, cleared in api_pools:
            refreshed = (
                meter.status == "ok"
                and meter.observed_at is not None
                and meter.observed_at > failed_at
                and 0 <= (now - meter.observed_at).total_seconds() < policy.max_age_s
            )
            if refreshed or (cleared and failed_at <= cleared <= now):
                continue
            if (pool.agent, pool.provider) != (agent, rec_provider):
                continue
            if pool.account is not None:
                if pool.agent == "claude" and (claude_account or None) != pool.account:
                    continue
                if pool.agent == "codex" and (codex_account or None) != pool.account:
                    continue
                # Any other agent with an explicit account falls through to full record read.
            return True
        return False

    return match


def shadow_decision(record: dict) -> dict:
    """Read and decide under the existing admission lock; never mutate the record."""
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.orchestration.dispatch_admission import admission_lock

    now = datetime.now(UTC)
    result = {"schema": "pool-shadow.v1", "observed_at": now.isoformat(), "shadow_only": True,
              "policy_version": None, "meter_sha256": None, "meters": {}}
    try:
        from lu_machinery.dispatcher.store import list_tasks

        policy = read_policy()
        sources = budget_sources(shared_budget(), now)
        meters = pool_meters(policy, sources)
        candidates = list_tasks(
            include_archive=True,
            statuses=frozenset({"failed", "rate_limited"}),
            match_metadata=_exhaustion_filter(meters, policy, now),
        )
        meters = apply_exhaustion(meters, policy, candidates, now)
        with admission_lock(tasks_dir()):
            decision = choose_pool(Route(record["agent"], record["model"], record.get("provider")),
                                   Task(), meters, policy, now)
            result.update(decision=type(decision).__name__, **asdict(decision), policy_version=policy.version,
                          meters=asdict_meter(meters),
                          pool_sources={p.key: p.source for p in policy.pools},
                          meter_sha256=hashlib.sha256(json.dumps(asdict_meter(meters), sort_keys=True).encode()).hexdigest())
    except Exception:
        # Shadow telemetry can never become a new admission gate. Private exception text stays private.
        result.update(decision="Refused", reasons=["shadow_inputs_not_checked"], rejected=[])
    return result


def asdict_meter(meters: dict[str, Meter]) -> dict:
    return {key: {"observed_at": m.observed_at.isoformat() if m.observed_at else None,
                  "status": m.status, "windows": [dict(asdict(w), ends_at=w.ends_at.isoformat() if w.ends_at else None)
                                                   for w in m.windows]} for key, m in meters.items()}
