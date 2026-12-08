"""Light prepaid USD status helpers for fleet usage / capacity_pick.

Kept free of Monitor ``state_router`` and ``agent_identity`` so
``python -m scripts.fleet.usage show`` works on notebook checkouts that
only have a Monitor URL (no editable ``learn_ukrainian_v4_runtime``).
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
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
# https://developers.openai.com/api/docs/pricing, standard short context.
# USD per million uncached input, cached input, and output tokens.
_CODEX_API_PRICES = {
    "gpt-6.2-sol": (Decimal("2"), Decimal("0.10"), Decimal("10")),
    "gpt-6.2-astra": (Decimal("8"), Decimal("0.40"), Decimal("40")),
    "gpt-6-luna": (Decimal("0.10"), Decimal("0.01"), Decimal("0.50")),
}
_CODEX_API_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
# What one task-record file version contributes: its start, run identity and cost, or None
# when that version is no codex API run. Keyed by path and the version's stat stamp.
_CodexApiRun = tuple[datetime | None, tuple[str, str] | None, Decimal | None] | None
_Stamp = tuple[int, int, int, int, int]
# The last scan's runs by path, for one tasks directory. Each scan publishes a new map holding only
# the files it saw since the grant, so vanished and rewritten versions leave it at once.
_last_runs: tuple[str, dict[str, tuple[_Stamp, _CodexApiRun]]] = ("", {})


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


def _codex_api_run(path: Path, record: Mapping[str, Any] | None) -> _CodexApiRun:
    """The run one record version contributes to the estimate, or None when it is no codex API run."""
    if not record or record.get("agent") != "codex" or record.get("codex_account") not in ("api", "a-api"):
        return None
    started = parse_utc_timestamp(record.get("started_at"))
    if started is None:
        return None, None, None
    # Restore and archive can expose the same run twice. Re-dispatch of a
    # task ID has a separate nonce and must still count as another run.
    run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
    return started, run, _codex_api_run_cost(record)


def codex_api_credit_estimate(
    tasks_dir: Path, *, now: datetime, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Estimate from dispatch records, assigning each run to its UTC start date."""
    env = os.environ if environ is None else environ
    now = now.astimezone(UTC)
    row: dict[str, Any] = {
        "kind": "prepaid_credits",
        "currency": "USD",
        "source": CODEX_API_ESTIMATE_SOURCE,
        "price_table_date": CODEX_API_PRICE_DATE,
        "fetched_at": now.isoformat(),
        "freshness": "unavailable",
        "status": "unknown",
        "balance_probe_state": "unknown",
        "reference_budget_usd": None,
        "estimated_remaining_usd": None,
        "usage_daily_usd": None,
        "usage_usd": None,
    }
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
    row["starts_on"] = grant.isoformat()
    if grant > now.date():
        row["balance_probe_state"] = "grant_not_started"
        return row

    grant_mtime = datetime.combine(grant, time.min, tzinfo=UTC).timestamp()
    total = today = Decimal(0)
    unknown = unknown_today = read_errors = 0
    seen: set[tuple[str, str]] = set()

    def note_read_error(_path: Path, _error: OSError) -> None:
        nonlocal read_errors
        read_errors += 1

    global _last_runs
    directory_key = os.fspath(tasks_dir)
    previous = _last_runs[1] if _last_runs[0] == directory_key else {}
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
                codex_run = known[1]
            else:
                codex_run = _codex_api_run(path, read_cached_task_record(path, tasks_dir=tasks_dir))
        except (OSError, ValueError):
            read_errors += 1
            continue
        current[key] = (stamp, codex_run)
        if codex_run is None:
            continue
        started, run, cost = codex_run
        if started is None or started > now:
            unknown += 1
            unknown_today += 1
            continue
        if started.date() < grant:
            continue
        if run in seen:
            continue
        seen.add(cast("tuple[str, str]", run))
        is_today = started.date() == now.date()
        if cost is None:
            unknown += 1
            unknown_today += int(is_today)
        else:
            total += cost
            if is_today:
                today += cost

    _last_runs = (directory_key, current)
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
