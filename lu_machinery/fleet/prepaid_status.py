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
from lu_machinery.common.task_store_paths import collector_task_batch, read_monitor_task
from lu_machinery.dispatcher.store import TERMINAL, parse_utc_timestamp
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
# https://developers.openai.com/api/docs/models/gpt-6.2-sol and
# https://developers.openai.com/api/docs/guides/prompt-caching (default retention):
# USD per million uncached input, cached read, output (incl. reasoning), and cache-write tokens.
_OPENAI_STEP_PRICES: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {
    "gpt-6.2-sol": (Decimal("2"), Decimal("0.10"), Decimal("10"), Decimal("2.50")),
}
# Per-request long-context threshold (total input tokens: uncached + cache read + cache write)
# and long-context prices (2x input / 2x cached read / 1.5x output / 2x cache write over 272K).
_OPENAI_LONG_CONTEXT_TIERS: dict[str, tuple[int, tuple[Decimal, Decimal, Decimal, Decimal]]] = {
    "gpt-6.2-sol": (272_000, (Decimal("4"), Decimal("0.20"), Decimal("15"), Decimal("5"))),
}
_StepPrices = tuple[Decimal, Decimal, Decimal] | tuple[Decimal, Decimal, Decimal, Decimal]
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


def _opencode_step_cost(
    step: object,
    prices: _StepPrices,
    long_tier: tuple[int, _StepPrices] | None = None,
) -> tuple[Decimal, int] | None:
    """Price one OpenCode token map and return ``(usd, total_input_tokens)``, or ``None`` if malformed."""
    if not isinstance(step, dict):
        return None
    cache = step.get("cache", {})
    if not isinstance(cache, dict):
        return None
    counts = (step.get("input"), step.get("output"), step.get("reasoning", 0), cache.get("read", 0),
              cache.get("write", 0))
    tokens = tuple(_token_count(count) for count in counts)
    if any(count is None for count in tokens):
        return None
    uncached, output, reasoning, cache_read, cache_write = cast("tuple[int, int, int, int, int]", tokens)
    total_input = uncached + cache_read + cache_write
    active = long_tier[1] if long_tier is not None and total_input > long_tier[0] else prices
    # Gemini bills cache writes at the input rate (3-tuple); OpenAI bills them at a separate rate (4-tuple).
    cache_write_rate = active[3] if len(active) == 4 else active[0]
    cost = (
        uncached * active[0]
        + cache_write * cache_write_rate
        + cache_read * active[1]
        + (output + reasoning) * active[2]
    ) / 1_000_000
    return cost, total_input


def _opencode_step_tokens_cost(record: Mapping[str, Any], prices: tuple[Decimal, Decimal, Decimal]) -> Decimal | None:
    """OpenCode's summed step tokens: uncached input, output, reasoning and cache read/write, all disjoint.

    Only a ``done`` run's usage is complete: OpenCode reports tokens when a step finishes, so a run that
    ended any other way may have paid for a request whose step never finished. It reads unpriced. So does a
    provider failure that merged delivery settled as ``done``: the worker keeps ``provider_terminal_failure``
    true (and ``provider_terminal_status``) on it, and its usage is the same partial subtotal.
    """
    if _never_started(record):
        return Decimal(0)
    if record.get("status") != "done":
        return None
    if record.get("provider_terminal_failure") is not False or "provider_terminal_status" in record:
        return None
    priced = _opencode_step_cost(record.get("usage"), prices)
    return None if priced is None else priced[0]


def _gemini_api_run_cost(record: Mapping[str, Any]) -> Decimal | None:
    # The endpoint serves one model (its dispatch refuses any other), so the endpoint sets the price.
    return _opencode_step_tokens_cost(record, _GEMINI_API_PRICES)


def _openai_api_run_cost(record: Mapping[str, Any]) -> Decimal | None:
    """Price an OpenCode OpenAI API run per request (step) before summing, honoring long-context tiers.

    When ``step_usage`` is recorded, each request is priced against the model's context threshold (e.g.
    272,000 total input tokens for ``gpt-6.2-sol``). Historical records carrying only summed ``usage`` are
    priced only when total input is at or below that threshold (so no individual request could have crossed
    it); otherwise they return ``None`` (incomplete/unpriced) rather than undercounting spend.
    """
    if _never_started(record):
        return Decimal(0)
    if record.get("status") != "done":
        return None
    if record.get("provider_terminal_failure") is not False or "provider_terminal_status" in record:
        return None
    model = record.get("resolved_model") if record.get("resolved_model_known") is True else record.get("model")
    key = model.removeprefix("openai/") if isinstance(model, str) else None
    prices = _OPENAI_STEP_PRICES.get(key) if isinstance(key, str) else None
    if prices is None or key is None:
        return None
    long_tier = _OPENAI_LONG_CONTEXT_TIERS.get(key)
    usage = record.get("usage")
    if not isinstance(usage, dict):
        return None
    if "step_usage" in record and record["step_usage"] is not None:
        steps = record["step_usage"]
        if not isinstance(steps, list) or not steps:
            return None
        total = Decimal(0)
        for step in steps:
            priced = _opencode_step_cost(step, prices, long_tier)
            if priced is None:
                return None
            total += priced[0]
        return total
    flat = _opencode_step_cost(usage, prices)
    if flat is None:
        return None
    if long_tier is not None and flat[1] > long_tier[0]:
        return None  # summed totals above the per-request threshold cannot establish which requests crossed it
    return flat[0]


def _metered_run(path: Path, record: Mapping[str, Any], cost: Decimal | None) -> _CodexApiRun:
    started = parse_utc_timestamp(record.get("started_at"))
    if started is None:
        return None, None, None
    # Restore and archive can expose the same run twice. Re-dispatch of a
    # task ID has a separate nonce and must still count as another run.
    run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
    return started, run, cost


def _codex_api_run(path: Path, record: Mapping[str, Any] | None) -> _CodexApiRun:
    """The run one record version contributes to account a's OpenAI API credit estimate, or None."""
    if not record:
        return None
    if record.get("agent") == "codex" and record.get("codex_account") in ("api", "a-api"):
        return _metered_run(path, record, _codex_api_run_cost(record))
    if record.get("agent") == "opencode" and record.get("provider") == "openai-a":
        return _metered_run(path, record, _openai_api_run_cost(record))
    return None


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
                metered = run_of(path, read_monitor_task(path, tasks_dir=tasks_dir))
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


def _bound_opencode_credit_estimate(
    tasks_dir: Path,
    *,
    now: datetime,
    account: str,
    meter_prefix: str,
    price_date: str,
    load_binding: Callable[[str, Mapping[str, str] | None], Any],
    match_cost: Callable[[Mapping[str, Any]], tuple[bool, Decimal | None]],
    environ: Mapping[str, str] | None = None,
    launching_task_id: str | None = None,
) -> dict[str, Any]:
    now = now.astimezone(UTC)
    row = _credit_row(GEMINI_API_ESTIMATE_SOURCE, price_date, now)
    try:
        binding = load_binding(account, environ)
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
        if not record:
            return None
        matched, cost = match_cost(record)
        if not matched:
            return None
        if (launching_task_id is not None and record.get("task_id") == launching_task_id
                and record.get("status") == "spawning" and record.get("usage") is None):
            return None
        metered = _metered_run(path, record, cost)
        if metered is not None and metered[0] is not None and metered[0] < since:
            finished = parse_utc_timestamp(record.get("finished_at"))
            if finished is None or finished > since:
                # Part of this run's spend may postdate the Billing reading: unpriced from the reading on.
                return since, metered[1], None
        return metered

    # Each record's projection depends on the reading instant and, for a launch check, on the launching task,
    # so both are part of the projection cache key.
    meter = f"{meter_prefix}:{account}:{since.isoformat()}"
    if launching_task_id is not None:
        meter += f":launch:{launching_task_id}"
    return _estimate_spend(row, meter, tasks_dir, now=now, since=since,
                           budget=binding.budget_usd, alert_fraction=_GEMINI_API_ALERT_FRACTION, run_of=run_of,
                           always_read=lambda: _active_records(tasks_dir))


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

    endpoints = [name for name, label in GEMINI_ENDPOINTS.items() if label == account]
    if len(endpoints) != 1:
        row = _credit_row(GEMINI_API_ESTIMATE_SOURCE, GEMINI_API_PRICE_DATE, now.astimezone(UTC))
        row["balance_probe_state"] = "binding_unavailable"
        return row
    target = endpoints[0]

    def match_cost(record: Mapping[str, Any]) -> tuple[bool, Decimal | None]:
        if record.get("agent") == "opencode" and record.get("provider") == target:
            return True, _gemini_api_run_cost(record)
        return False, None

    return _bound_opencode_credit_estimate(
        tasks_dir, now=now, account=account, meter_prefix="gemini", price_date=GEMINI_API_PRICE_DATE,
        load_binding=gemini_api_binding, match_cost=match_cost, environ=environ, launching_task_id=launching_task_id,
    )


def openai_api_credit_estimate(
    tasks_dir: Path, *, now: datetime, account: str, environ: Mapping[str, str] | None = None,
    launching_task_id: str | None = None,
) -> dict[str, Any]:
    """One account's OpenAI API credit left for ``opencode --provider openai-<account>``.

    Account ``a`` shares its credit pool (``codex:a:api_credit``) with ``codex --codex-account api``, so both
    routes count against its estimate. Account ``b`` draws ``codex:b:api_credit`` through ``openai-b``.
    """
    from lu_machinery.dispatcher.providers.opencode import OPENAI_ENDPOINTS, openai_api_binding

    endpoints = [name for name, label in OPENAI_ENDPOINTS.items() if label == account]
    if len(endpoints) != 1:
        row = _credit_row(CODEX_API_ESTIMATE_SOURCE, CODEX_API_PRICE_DATE, now.astimezone(UTC))
        row["balance_probe_state"] = "binding_unavailable"
        return row
    target = endpoints[0]

    def match_cost(record: Mapping[str, Any]) -> tuple[bool, Decimal | None]:
        if record.get("agent") == "opencode" and record.get("provider") == target:
            return True, _openai_api_run_cost(record)
        if account == "a" and record.get("agent") == "codex" and record.get("codex_account") in ("api", "a-api"):
            return True, _codex_api_run_cost(record)
        return False, None

    return _bound_opencode_credit_estimate(
        tasks_dir, now=now, account=account, meter_prefix="openai", price_date=CODEX_API_PRICE_DATE,
        load_binding=openai_api_binding, match_cost=match_cost, environ=environ, launching_task_id=launching_task_id,
    )


def _active_records(tasks_dir: Path) -> Iterable[tuple[Path, Mapping[str, Any]]]:
    """The live task records admission counts (spawning or running), however long ago each was written."""
    from lu_machinery.orchestration.dispatch_admission import iter_active_records

    batch = collector_task_batch(tasks_dir)
    if batch is not None:
        return batch.matching(frozenset({"spawning", "running"}), archive=False)
    return iter_active_records(tasks_dir)


def gemini_api_credit_estimates(
    tasks_dir: Path, *, now: datetime, environ: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Both accounts' Gemini API credit rows, keyed by account label; an unbound account reads unknown."""
    from lu_machinery.dispatcher.providers.opencode import GEMINI_ENDPOINTS

    return {account: gemini_api_credit_estimate(tasks_dir, now=now, account=account, environ=environ)
            for account in dict.fromkeys(GEMINI_ENDPOINTS.values())}


# Claude API credits on the API-key accounts (owner confirmation 2026-12-10: they pay our Claude Code
# dispatches). https://platform.claude.com/docs/en/about-claude/pricing, standard (non-batch) prices:
# USD per million uncached input, 5-minute cache write, 1-hour cache write, cache read and output tokens
# (output includes thinking). Haiku 5.5 is priced at its base tier (prompts up to 100k tokens): a run's
# totals cannot show which of its requests crossed that line, so its cost is a lower bound.
CLAUDE_API_PRICE_DATE = "2026-12-10"
_CLAUDE_API_PRICES = {
    "claude-opus-5-5": (Decimal("4"), Decimal("5"), Decimal("8"), Decimal("0.20"), Decimal("20")),
    "claude-opus-5-6": (Decimal("4"), Decimal("5"), Decimal("8"), Decimal("0.20"), Decimal("20")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("2.50"), Decimal("4"), Decimal("0.10"), Decimal("10")),
    "claude-sonnet-5-6": (Decimal("2"), Decimal("2.50"), Decimal("4"), Decimal("0.10"), Decimal("10")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.125"), Decimal("0.20"), Decimal("0.01"), Decimal("0.50")),
    "claude-fable-5-2": (Decimal("8"), Decimal("10"), Decimal("16"), Decimal("0.20"), Decimal("40")),
    "claude-fable-5-1": (Decimal("10"), Decimal("12.50"), Decimal("20"), Decimal("0.25"), Decimal("50")),
}
_CLAUDE_TIERED_MODELS = frozenset({"claude-haiku-5-5"})
# A workspace-write run of these models may consult the Opus advisor (providers.claude.advisor_enabled),
# billed at Opus prices. The record keeps the main model's usage only, so such a run's cost is a lower bound.
_CLAUDE_ADVISED_MODELS = frozenset({"claude-sonnet-5-5", "claude-haiku-5-5"})
# Fast mode doubles every listed price (Opus 5.5 $8/$40, Fable 5.2 $16/$80); US-only inference is 1.1x.
_CLAUDE_FAST_MODELS = frozenset({"claude-opus-5-5", "claude-fable-5-2"})
_CLAUDE_SPEED = {"standard": Decimal(1), "fast": Decimal(2)}
_CLAUDE_GEO = {"global": Decimal(1), "us": Decimal("1.1")}
# The API-key dispatch labels whose runs draw a credit pool, per agent, and the labels their task
# records carry (Codex account a's key is also recorded as ``a-api``, as in the Codex estimate).
CREDIT_POOL_ACCOUNTS = {
    "codex": {"api": frozenset({"api", "a-api"})},
    "claude": {"kk": frozenset({"kk"}), "szb": frozenset({"szb"})},
    "opencode": {"b": frozenset({"openai-b"})},
}
# What one task-record file version adds to the credit pools: (agent, dispatch label, start, run identity,
# cost or None when it cannot be priced, cost is a lower bound), or None. Keyed by path and stat stamp.
_CreditRun = tuple[str, str, datetime, tuple[str, str], Decimal | None, bool] | None
_last_credit_runs: tuple[str, dict[str, tuple[_Stamp, _CreditRun]]] = ("", {})


def _never_started(record: Mapping[str, Any]) -> bool:
    """Whether the dispatcher refused this run before its provider started: it spent nothing, exactly."""
    reason = record.get("never_started_reason")
    return record.get("usage") is None and isinstance(reason, str) and bool(reason)


def _reported_claude_cost(usage: Mapping[str, Any]) -> Decimal | None:
    """Prefer the CLI's total, or sum its USD costs when it priced every model."""
    total = usage.get("total_cost_usd")
    if isinstance(total, (int, float)) and not isinstance(total, bool) and 0 <= total < 2**53:
        return Decimal(str(total))
    models = usage.get("modelUsage")
    if not isinstance(models, dict) or not models:
        return None
    costs = []
    for model in models.values():
        cost = model.get("costUSD") if isinstance(model, dict) else None
        if not isinstance(cost, (int, float)) or isinstance(cost, bool) or not 0 <= cost < 2**53:
            return None
        costs.append(Decimal(str(cost)))
    return sum(costs, Decimal(0))


def _claude_api_run_cost(record: Mapping[str, Any]) -> tuple[Decimal | None, bool]:
    """A Claude run's USD cost and whether the known cost covers only part of the run."""
    usage = record.get("usage")
    if _never_started(record):
        return Decimal(0), False
    if not isinstance(usage, dict):
        return None, True
    partial = "claude_usage_unknown_reason" in usage
    if (reported := _reported_claude_cost(usage)) is not None:
        return reported, partial
    # Historical records carry only the main model's token counters. Retain the estimated
    # subtotal while the advisor, Haiku's long-context tier, or an interruption may add cost.
    model = record.get("resolved_model") if record.get("resolved_model_known") is True else record.get("model")
    if not isinstance(model, str):
        return None, True
    prices = _CLAUDE_API_PRICES.get(model)
    speed_name, geo_name = usage.get("speed", "standard"), usage.get("inference_geo", "global")
    speed = _CLAUDE_SPEED.get(speed_name) if isinstance(speed_name, str) else None
    geo = _CLAUDE_GEO.get(geo_name) if isinstance(geo_name, str) else None
    if prices is None or speed is None or geo is None or (speed != 1 and model not in _CLAUDE_FAST_MODELS):
        return None, True
    split = usage.get("cache_creation", {})
    if not isinstance(split, dict):
        return None, True
    counts = (usage.get("input_tokens"), split.get("ephemeral_5m_input_tokens", 0),
              split.get("ephemeral_1h_input_tokens", 0), usage.get("cache_read_input_tokens", 0),
              usage.get("output_tokens"), usage.get("cache_creation_input_tokens", 0))
    if any(type(count) is not int or not 0 <= count < 2**53 for count in counts):
        return None, True
    uncached, write_5m, write_1h, read, output, written = cast("tuple[int, int, int, int, int, int]", counts)
    if write_5m + write_1h != written:
        return None, True  # the cache write split does not account for every written token
    priced = (uncached * prices[0] + write_5m * prices[1] + write_1h * prices[2] + read * prices[3]
              + output * prices[4])
    partial = (
        partial or "modelUsage" in usage or "total_cost_usd" in usage or record.get("status") != "done"
        or record.get("provider_terminal_failure") is True or model in _CLAUDE_TIERED_MODELS
        or (record.get("mode") == "workspace-write" and model in _CLAUDE_ADVISED_MODELS)
    )
    return priced * speed * geo / 1_000_000, partial


def _credit_run(path: Path, record: Mapping[str, Any] | None) -> _CreditRun:
    """The settled API-key run one record version adds to a credit pool, or None."""
    if not record or record.get("status") not in TERMINAL:
        return None  # not a run, or still in flight: its usage is not final yet
    agent = record.get("agent")
    if agent == "opencode":
        provider = record.get("provider")
        started = parse_utc_timestamp(record.get("started_at"))
        if started is None or provider not in ("openai-a", "openai-b"):
            return None
        run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
        if provider == "openai-a":
            # Account a's OpenAI API credits (codex:a:api_credit) are shared with codex --codex-account api.
            return "codex", "api", started, run, _openai_api_run_cost(record), False
        return "opencode", "b", started, run, _openai_api_run_cost(record), False
    accounts = CREDIT_POOL_ACCOUNTS.get(agent) if isinstance(agent, str) else None
    recorded = record.get(f"{agent}_account") if accounts else None
    label = next((label for label, names in (accounts or {}).items()
                  if isinstance(recorded, str) and recorded in names), None)
    started = parse_utc_timestamp(record.get("started_at"))
    if label is None or started is None:
        return None  # another route, or a settled run that never started and spent nothing
    run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
    if agent == "claude":
        cost, partial = _claude_api_run_cost(record)
        return agent, label, started, run, cost, partial
    return cast(str, agent), label, started, run, _codex_api_run_cost(record), False


def api_credit_cycle_spends(
    tasks_dir: Path, starts: Mapping[tuple[str, str], date], *, now: datetime,
) -> dict[tuple[str, str], tuple[float, bool]]:
    """Each credit pool's spend this cycle, in one pass over the dispatch task store.

    ``starts`` maps a pool's route (agent, dispatch label) to its cycle's first UTC day. The result
    maps it to (USD spent by its settled runs that started from that day to ``now``, lower bound).
    Claude's reported USD amounts take precedence over token estimates. A partial settled run
    contributes the amount it is known to have spent and makes the spend a lower bound.
    An unpriced run, an unreadable record or a run dated after ``now`` makes it a lower bound
    with no known contribution. A run still in flight counts once it settles. A store whose
    own directory cannot be listed (missing or unreadable) raises its ``OSError``.
    """
    global _last_credit_runs
    now = now.astimezone(UTC)
    totals = {route: Decimal(0) for route in starts}
    lower = dict.fromkeys(starts, False)
    if not starts:
        return {}
    oldest = datetime.combine(min(starts.values()), time.min, tzinfo=UTC).timestamp()
    read_errors = 0
    root_error: OSError | None = None

    def note_read_error(path: Path, error: OSError) -> None:
        nonlocal read_errors, root_error
        read_errors += 1
        if path == tasks_dir:
            root_error = error

    directory_key = os.fspath(tasks_dir)
    previous = _last_credit_runs[1] if _last_credit_runs[0] == directory_key else {}
    current: dict[str, tuple[_Stamp, _CreditRun]] = {}
    seen: set[tuple[str, str]] = set()
    for path, info in iter_task_record_stats(
        tasks_dir, include_archive=True, on_error=note_read_error, report_non_regular=True,
    ):
        key = os.fspath(path)
        try:
            if info is None:
                info = path.stat()
            # Dispatch writes the record at admission and settlement: an older file version holds no run
            # that started in any cycle asked for.
            if info.st_mtime < oldest:
                continue
            stamp = (info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_dev, info.st_ino)
            known = previous.get(key)
            credit_run = known[1] if known is not None and known[0] == stamp else _credit_run(
                path, read_monitor_task(path, tasks_dir=tasks_dir))
        except (OSError, ValueError):
            read_errors += 1
            continue
        current[key] = (stamp, credit_run)
        if credit_run is None:
            continue
        agent, label, started, run, cost, partial = credit_run
        route = (agent, label)
        if route not in starts or started.date() < starts[route] or run in seen:
            continue
        seen.add(run)
        if started > now or cost is None:
            lower[route] = True
            continue
        totals[route] += cost
        lower[route] = lower[route] or partial
    if root_error is not None:
        raise root_error
    _last_credit_runs = (directory_key, current)
    return {route: (float(total), lower[route] or read_errors > 0) for route, total in totals.items()}


def load_prepaid_budgets(budget_config_path: Path | None = None) -> dict[str, Any]:
    path = budget_config_path or machinery_path("config/agent_budgets.yaml")
    from lu_machinery.config_layer.loader import read_runtime_yaml

    try:
        data = read_runtime_yaml(path)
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
