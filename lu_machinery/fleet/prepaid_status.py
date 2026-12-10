"""Light prepaid USD status helpers for fleet usage / capacity_pick.

Kept free of Monitor ``state_router`` and ``agent_identity`` so
``python -m scripts.fleet.usage show`` works on notebook checkouts that
only have a Monitor URL (no editable ``learn_ukrainian_v4_runtime``).
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, load_codex_account_binding
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.task_store_paths import read_cached_task_record
from lu_machinery.dispatcher.store import parse_utc_timestamp
from lu_machinery.orchestration.task_record_store import iter_task_record_stats

DEFAULT_NEAR_CAP_USD = 5.0
DEFAULT_WARM_USD = 20.0

CODEX_API_PRICE_DATE = "2026-12-02"
CODEX_API_ESTIMATE_SOURCE = "dispatch_token_estimate"
GEMINI_API_ESTIMATE_SOURCE = CODEX_API_ESTIMATE_SOURCE
# https://developers.openai.com/api/docs/pricing, standard short context.
# USD per million uncached input, cached input, and output tokens.
_CODEX_API_PRICES = {
    "gpt-6.2-sol": (Decimal("2"), Decimal("0.10"), Decimal("10")),
    "gpt-6.2-astra": (Decimal("8"), Decimal("0.40"), Decimal("40")),
    "gpt-6-luna": (Decimal("0.10"), Decimal("0.01"), Decimal("0.50")),
}
_CODEX_API_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
# Gemini API credits (owner order 2026-12-10). https://aistudio.google.com/docs/pricing, Gemini 4 Neon,
# standard paid tier: USD per million input, cached (implicit caching) input, and output tokens, thinking included.
GEMINI_API_PRICE_DATE = "2026-12-10"
_GEMINI_API_PRICES = (Decimal("3"), Decimal("0.15"), Decimal("15"))
_GEMINI_API_ALERT_FRACTION = Decimal("0.8")
# What one task-record file version contributes: its start, run identity and cost, or None
# when that version is no run of the metered route. Keyed by path and the version's stat stamp.
_CodexApiRun = tuple[datetime | None, tuple[str, str] | None, Decimal | None] | None
_Stamp = tuple[int, int, int, int, int]
# The last scan's runs by path, per meter and tasks directory. Each scan publishes a new map holding
# only the files it saw since the grant, so vanished and rewritten versions leave it at once.
_last_runs: dict[str, tuple[str, dict[str, tuple[_Stamp, _CodexApiRun]]]] = {}


def _codex_api_run_cost(record: Mapping[str, Any]) -> Decimal | None:
    usage = record.get("usage")
    if usage is None and isinstance(record.get("never_started_reason"), str) and record["never_started_reason"]:
        return Decimal(0)
    if not isinstance(usage, dict):
        return None
    model = record.get("resolved_model") if record.get("resolved_model_known") is True else record.get("model")
    prices = _CODEX_API_PRICES.get(model) if isinstance(model, str) else None
    if prices is None:
        return None
    tokens = tuple(usage.get(key) for key in _CODEX_API_TOKENS)
    if any(type(count) is not int or not 0 <= count < 2**53 for count in tokens):
        return None
    total_input, cached_input, output = cast("tuple[int, int, int]", tokens)
    if cached_input > total_input:
        return None
    return ((total_input - cached_input) * prices[0] + cached_input * prices[1] + output * prices[2]) / 1_000_000


def _token_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


def _gemini_api_run_cost(record: Mapping[str, Any]) -> Decimal | None:
    """OpenCode's summed step tokens: uncached input, output, reasoning and cache read/write, all disjoint.

    Only a ``done`` run's usage is complete: OpenCode reports tokens when a step finishes, so a run that
    ended any other way may have paid for a request whose step never finished. It reads unpriced. So does a
    provider failure that merged delivery settled as ``done``: the worker keeps ``provider_terminal_failure``
    true (and ``provider_terminal_status``) on it, and its usage is the same partial subtotal.
    """
    usage = record.get("usage")
    if usage is None and isinstance(record.get("never_started_reason"), str) and record["never_started_reason"]:
        return Decimal(0)
    if not isinstance(usage, dict) or record.get("status") != "done":
        return None
    if record.get("provider_terminal_failure") is not False or "provider_terminal_status" in record:
        return None
    # The endpoint serves one model (its dispatch refuses any other), so the endpoint sets the price.
    prices = _GEMINI_API_PRICES
    cache = usage.get("cache", {})
    if not isinstance(cache, dict):
        return None
    counts = (usage.get("input"), usage.get("output"), usage.get("reasoning", 0), cache.get("read", 0),
              cache.get("write", 0))
    tokens = tuple(_token_count(count) for count in counts)
    if any(count is None for count in tokens):
        return None
    uncached, output, reasoning, cache_read, cache_write = cast("tuple[int, int, int, int, int]", tokens)
    # A cache write is billed as input; the price table's output price includes thinking.
    return ((uncached + cache_write) * prices[0] + cache_read * prices[1] + (output + reasoning) * prices[2]) / 1_000_000


def _metered_run(path: Path, record: Mapping[str, Any], cost: Decimal | None) -> _CodexApiRun:
    started = parse_utc_timestamp(record.get("started_at"))
    if started is None:
        return None, None, None
    # Restore and archive can expose the same run twice. Re-dispatch of a
    # task ID has a separate nonce and must still count as another run.
    run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
    return started, run, cost


def _codex_api_run(path: Path, record: Mapping[str, Any] | None) -> _CodexApiRun:
    """The run one record version contributes to the estimate, or None when it is no codex API run."""
    if not record or record.get("agent") != "codex" or record.get("codex_account") not in ("api", "a-api"):
        return None
    return _metered_run(path, record, _codex_api_run_cost(record))


def _credit_row(source: str, price_date: str, now: datetime) -> dict[str, Any]:
    return {
        "kind": "prepaid_credits",
        "currency": "USD",
        "source": source,
        "price_table_date": price_date,
        "fetched_at": now.isoformat(),
        "freshness": "unavailable",
        "status": "unknown",
        "balance_probe_state": "unknown",
        "reference_budget_usd": None,
        "estimated_remaining_usd": None,
        "usage_daily_usd": None,
        "usage_usd": None,
    }


def _estimate_spend(
    row: dict[str, Any], meter: str, tasks_dir: Path, *, now: datetime, since: datetime, budget: Decimal,
    alert_fraction: Decimal, run_of: Callable[[Path, Mapping[str, Any] | None], _CodexApiRun],
    always_read: Callable[[], Iterable[tuple[Path, Mapping[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """Fill ``row`` from dispatch records of runs started at or after ``since`` (an aware instant).

    The scan skips record files last written before ``since``. ``always_read`` yields records to consider
        even so (a live run's record can keep its pre-``since`` write time until it settles). They are read first,
    and a live record counts only when the directory scan that follows did not read that file: the scan's
    version is the newer one. A run live at the first read and settled before the scan reaches it is read by
    the scan (its settlement write postdates ``since``); one settled after is counted from its live record. No
    run can settle unseen between the two reads.
    """
    row["starts_on"] = since.astimezone(UTC).date().isoformat()
    if since > now:
        row["balance_probe_state"] = "grant_not_started"
        return row

    grant_mtime = since.timestamp()
    total = today = Decimal(0)
    unknown = unknown_today = read_errors = 0
    seen: set[tuple[str, str]] = set()

    def note_read_error(_path: Path, _error: OSError) -> None:
        nonlocal read_errors
        read_errors += 1

    def count(metered: _CodexApiRun) -> None:
        nonlocal total, today, unknown, unknown_today
        if metered is None:
            return
        started, run, cost = metered
        if started is None or started > now:
            unknown += 1
            unknown_today += 1
            return
        if started < since or run in seen:
            return
        seen.add(cast("tuple[str, str]", run))
        is_today = started.date() == now.date()
        if cost is None:
            unknown += 1
            unknown_today += int(is_today)
        else:
            total += cost
            if is_today:
                today += cost

    live = [] if always_read is None else [(os.fspath(path), run_of(path, record)) for path, record in always_read()]

    directory_key = os.fspath(tasks_dir)
    last = _last_runs.get(meter)
    previous = last[1] if last is not None and last[0] == directory_key else {}
    current: dict[str, tuple[_Stamp, _CodexApiRun]] = {}
    for path, info in iter_task_record_stats(
        tasks_dir, include_archive=True, on_error=note_read_error, report_non_regular=True,
    ):
        key = os.fspath(path)
        try:
            if info is None:
                info = path.stat()
            # Dispatch writes the record at admission and settlement. Pre-grant
            # file versions cannot contain a run that started during the grant.
            if info.st_mtime < grant_mtime:
                continue
            # The stat precedes the read, so a version rewritten in between is read again next scan.
            stamp = (info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_dev, info.st_ino)
            known = previous.get(key)
            if known is not None and known[0] == stamp:
                metered = known[1]
            else:
                metered = run_of(path, read_cached_task_record(path, tasks_dir=tasks_dir))
        except (OSError, ValueError):
            read_errors += 1
            continue
        current[key] = (stamp, metered)
        count(metered)
    for key, metered in live:
        if key not in current:  # a version the scan skipped as written before ``since``, or settled after it passed
            count(metered)

    _last_runs[meter] = (directory_key, current)
    incomplete = bool(unknown or read_errors)
    # A known subtotal can already justify the warning even if another run is
    # unpriced. Withhold remaining credit whenever that subtotal is incomplete.
    row.update(
        balance_probe_state="incomplete_estimate" if incomplete else "ok",
        freshness="fresh",
        age_s=0.0,
        status="near_cap" if total >= budget * alert_fraction else "unknown" if incomplete else "cool",
        usage_daily_usd=None if unknown_today or read_errors else float(today),
        usage_usd=None if incomplete else float(total),
        estimated_remaining_usd=None if incomplete else float(max(Decimal(0), budget - total)),
        unpriced_runs=unknown,
        unreadable_records=read_errors,
    )
    return row


def codex_api_credit_estimate(
    tasks_dir: Path, *, now: datetime, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Estimate from dispatch records, assigning each run to its UTC start date."""
    env = os.environ if environ is None else environ
    now = now.astimezone(UTC)
    row = _credit_row(CODEX_API_ESTIMATE_SOURCE, CODEX_API_PRICE_DATE, now)
    try:
        budget = load_codex_account_binding(environ=env).budget_usd
    except CodexAccountRefused:
        row["balance_probe_state"] = "binding_unavailable"
        return row
    if not 0 < budget <= Decimal("1e15"):
        row["balance_probe_state"] = "invalid_credit_settings"
        return row
    row["reference_budget_usd"] = float(budget)
    try:
        grant = date.fromisoformat(env.get("LU_CODEX_API_CREDIT_GRANTED_ON", "2026-12-02"))
        alert_fraction = Decimal(env.get("LU_CODEX_API_CREDIT_ALERT_FRACTION", "0.8"))
    except (ValueError, InvalidOperation):
        row["balance_probe_state"] = "invalid_credit_settings"
        return row
    if not alert_fraction.is_finite() or not 0 < alert_fraction < 1:
        row["balance_probe_state"] = "invalid_credit_settings"
        return row
    return _estimate_spend(row, "codex", tasks_dir, now=now, since=datetime.combine(grant, time.min, tzinfo=UTC),
                           budget=budget, alert_fraction=alert_fraction, run_of=_codex_api_run)


def gemini_api_credit_estimate(
    tasks_dir: Path, *, now: datetime, account: str, environ: Mapping[str, str] | None = None,
    launching_task_id: str | None = None,
) -> dict[str, Any]:
    """One Google AI plan account's Gemini API credit left: its claimed credit minus the estimated spend.

    The spend is priced from the token usage of its endpoint's dispatch runs (``opencode`` with
    ``--provider gemini-<account>``) started at or after the binding's ``observed_at`` instant; a run that
    started before it and settled after it (or not yet) straddles the reading and keeps the estimate
    incomplete. The key alone says nothing:
    once the credit is used up the same key bills the paid balance, so anything unknown reads unknown.
    Past the binding's ``valid_until`` the oldest included grant may have expired: the row reads unknown.
    ``launching_task_id`` leaves out that task's own pre-launch record (``spawning``, no usage yet) for the
    spawn-time check of that run; every other run without usage keeps the estimate incomplete.
    """
    from lu_machinery.dispatcher.providers.opencode import GEMINI_ENDPOINTS, gemini_api_binding

    now = now.astimezone(UTC)
    row = _credit_row(GEMINI_API_ESTIMATE_SOURCE, GEMINI_API_PRICE_DATE, now)
    endpoints = [name for name, label in GEMINI_ENDPOINTS.items() if label == account]
    if len(endpoints) != 1:
        row["balance_probe_state"] = "binding_unavailable"
        return row
    try:
        binding = gemini_api_binding(account, environ)
    except ValueError:
        row["balance_probe_state"] = "binding_unavailable"
        return row
    row["reference_budget_usd"] = float(binding.budget_usd)
    row["valid_until"] = binding.valid_until.isoformat()
    since = binding.observed_at
    if now.date() > binding.valid_until:
        row["balance_probe_state"] = "credit_validity_ended"
        return row

    def run_of(path: Path, record: Mapping[str, Any] | None) -> _CodexApiRun:
        if not record or record.get("agent") != "opencode" or record.get("provider") != endpoints[0]:
            return None
        if (launching_task_id is not None and record.get("task_id") == launching_task_id
                and record.get("status") == "spawning" and record.get("usage") is None):
            return None
        metered = _metered_run(path, record, _gemini_api_run_cost(record))
        if metered is not None and metered[0] is not None and metered[0] < since:
            finished = parse_utc_timestamp(record.get("finished_at"))
            if finished is None or finished > since:
                # Part of this run's spend may postdate the Billing reading: unpriced from the reading on.
                return since, metered[1], None
        return metered

    # Each record's projection depends on the reading instant and, for a launch check, on the launching task,
    # so both are part of the projection cache key.
    meter = f"gemini:{account}:{since.isoformat()}"
    if launching_task_id is not None:
        meter += f":launch:{launching_task_id}"
    return _estimate_spend(row, meter, tasks_dir, now=now, since=since,
                           budget=binding.budget_usd, alert_fraction=_GEMINI_API_ALERT_FRACTION, run_of=run_of,
                           always_read=lambda: _active_records(tasks_dir))


def _active_records(tasks_dir: Path) -> Iterable[tuple[Path, Mapping[str, Any]]]:
    """The live task records admission counts (spawning or running), however long ago each was written."""
    from lu_machinery.orchestration.dispatch_admission import iter_active_records

    return iter_active_records(tasks_dir)


def gemini_api_credit_estimates(
    tasks_dir: Path, *, now: datetime, environ: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Both accounts' Gemini API credit rows, keyed by account label; an unbound account reads unknown."""
    from lu_machinery.dispatcher.providers.opencode import GEMINI_ENDPOINTS

    return {account: gemini_api_credit_estimate(tasks_dir, now=now, account=account, environ=environ)
            for account in dict.fromkeys(GEMINI_ENDPOINTS.values())}


def load_prepaid_budgets(budget_config_path: Path | None = None) -> dict[str, Any]:
    path = budget_config_path or machinery_path("config/agent_budgets.yaml")
    try:
        import yaml
    except ImportError:  # pragma: no cover
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError:
        return {}
    return data if isinstance(data, dict) else {}


def api_account_remaining_usd(lane: str, account: dict[str, Any]) -> float | None:
    """OpenRouter: min(key-cap, account balance). DeepSeek: USD total_balance only."""
    if lane == "openrouter":
        candidates: list[float] = []
        for key in ("limit_remaining_usd", "account_remaining_usd"):
            value = account.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                candidates.append(float(value))
        return min(candidates) if candidates else None
    if lane == "deepseek" and str(account.get("currency") or "").upper() == "USD":
        total = account.get("total_balance")
        if isinstance(total, (int, float)) and not isinstance(total, bool) and math.isfinite(total):
            return float(total)
    return None


def api_lane_status_from_account(
    lane: str,
    account: dict[str, Any],
    budgets: dict[str, Any] | None = None,
) -> str:
    """Map a prepaid account probe to cool/warm/near_cap/unknown."""
    from lu_machinery.api.subscription_usage import _api_account_cache_ttl_s

    probe_state = str(account.get("probe_state") or "").upper()
    age = account.get("age_s")
    if (
        probe_state != "OK"
        or account.get("freshness") != "fresh"
        or not isinstance(age, (int, float))
        or isinstance(age, bool)
        or not math.isfinite(age)
        or not 0 <= age < _api_account_cache_ttl_s()
    ):
        return "unknown"
    if lane == "deepseek" and account.get("is_available") is False:
        return "near_cap"
    remaining = api_account_remaining_usd(lane, account)
    if remaining is None:
        return "unknown"
    config = (budgets if budgets is not None else load_prepaid_budgets()).get(lane) or {}
    if remaining <= 0 or remaining < float(config.get("near_cap_usd", DEFAULT_NEAR_CAP_USD)):
        return "near_cap"
    if remaining < float(config.get("warm_usd", DEFAULT_WARM_USD)):
        return "warm"
    return "cool"
