"""Light prepaid USD status helpers for fleet usage / capacity_pick.

Kept free of Monitor ``state_router`` and ``agent_identity`` so
``python -m scripts.fleet.usage show`` works on notebook checkouts that
only have a Monitor URL (no editable ``learn_ukrainian_v4_runtime``).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, load_codex_account_binding
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.task_store_paths import collector_task_batch, read_monitor_task
from lu_machinery.config_layer.agent_defaults import agent_default_model, opencode_settings
from lu_machinery.config_layer.loader import (
    config_cache_key,
    load_runtime_config,
    read_runtime_yaml,
    resolve_override_dir,
)
from lu_machinery.dispatcher.store import ACTIVE, TERMINAL, parse_utc_timestamp
from lu_machinery.orchestration.task_record_store import iter_task_record_stats

MODEL_PRICES_CONFIG = "model_prices.yaml"
MODEL_CATALOG_CONFIG = "model_catalog.yaml"
CODEX_API_ESTIMATE_SOURCE = "dispatch_token_estimate"
GEMINI_API_ESTIMATE_SOURCE = CODEX_API_ESTIMATE_SOURCE
_CODEX_API_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
_MAX_OPENCODE_STDOUT_LOG_BYTES = 64 * 1024 * 1024  # not-a-parameter: decompressed stdout log ceiling for legacy 429 audit
_LEGACY_OPENCODE_429_CUTOFF = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)  # not-a-parameter: fixed cut-off for pre-repair stdout-only 429 exception
_LEGACY_OPENCODE_429_UNMEASURED_MULTIPLIER = 2  # not-a-parameter: two-request ceiling for legacy stdout-only 429 records


@dataclass(frozen=True)
class _StepRates:
    input: Decimal
    cached_input: Decimal
    output: Decimal
    cache_write: Decimal | None = None


@dataclass(frozen=True)
class _LongContextTier:
    threshold_input_tokens: int
    rates: _StepRates


@dataclass(frozen=True)
class _ModelPrice:
    model_id: str
    date: str
    source: str
    input: Decimal
    output: Decimal
    cached_input: Decimal | None
    cache_write: Decimal | None
    cache_write_5m: Decimal | None
    cache_write_1h: Decimal | None
    long_context: _LongContextTier | None
    tiered_context: bool
    advised: bool
    fast_mode: bool


@dataclass(frozen=True)
class _CodexRouteConfig:
    agent: str
    account: str
    recorded_accounts: frozenset[str]
    shared_opencode_provider: str
    shared_openai_account: str


@dataclass(frozen=True)
class _ModelPricesSnapshot:
    cache_key: tuple[Any, ...]
    fingerprint: str
    by_name: Mapping[str, _ModelPrice]
    claude_speed: Mapping[str, Decimal]
    claude_geo: Mapping[str, Decimal]
    reserve_usd: Mapping[str, Decimal]
    codex_grant_date: str
    codex_alert_fraction: Decimal
    gemini_alert_fraction: Decimal
    codex_route: _CodexRouteConfig
    opencode_credit_routes: Mapping[str, tuple[str, str]]
    credit_pool_accounts: Mapping[str, Mapping[str, frozenset[str]]]

    def lookup(self, model: object) -> _ModelPrice | None:
        if not isinstance(model, str):
            return None
        text = model.strip()
        if not text:
            return None
        direct = self.by_name.get(text)
        if direct is not None:
            return direct
        stripped = text.split("/", 1)[1] if "/" in text else text
        if stripped in self.by_name:
            return self.by_name[stripped]
        base = stripped.split("[", 1)[0]
        return self.by_name.get(base)


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _opt_dec(entry: Mapping[str, Any], key: str) -> Decimal | None:
    return _dec(entry[key]) if key in entry else None


def _parse_model_prices(data: Mapping[str, Any], cache_key: tuple[Any, ...]) -> _ModelPricesSnapshot:
    fingerprint = hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    by_name: dict[str, _ModelPrice] = {}
    for model_id, raw in data["models"].items():
        lc_raw = raw.get("long_context")
        long_context: _LongContextTier | None = None
        if isinstance(lc_raw, Mapping):
            long_context = _LongContextTier(
                threshold_input_tokens=int(lc_raw["threshold_input_tokens"]),
                rates=_StepRates(
                    input=_dec(lc_raw["input"]),
                    cached_input=_dec(lc_raw["cached_input"]),
                    output=_dec(lc_raw["output"]),
                    cache_write=_opt_dec(lc_raw, "cache_write"),
                ),
            )
        price = _ModelPrice(
            model_id=str(model_id),
            date=str(raw["date"]),
            source=str(raw["source"]),
            input=_dec(raw["input"]),
            output=_dec(raw["output"]),
            cached_input=_opt_dec(raw, "cached_input"),
            cache_write=_opt_dec(raw, "cache_write"),
            cache_write_5m=_opt_dec(raw, "cache_write_5m"),
            cache_write_1h=_opt_dec(raw, "cache_write_1h"),
            long_context=long_context,
            tiered_context=bool(raw.get("tiered_context", False)),
            advised=bool(raw.get("advised", False)),
            fast_mode=bool(raw.get("fast_mode", False)),
        )
        by_name[price.model_id] = price
        for alias in raw.get("aliases") or ():
            by_name[str(alias)] = price

    mult = data["claude_multipliers"]
    est = data["credit_estimates"]
    codex_raw = est["codex_route"]
    codex_route = _CodexRouteConfig(
        agent=str(codex_raw["agent"]),
        account=str(codex_raw["account"]),
        recorded_accounts=frozenset(str(v) for v in codex_raw["recorded_accounts"]),
        shared_opencode_provider=str(codex_raw["shared_opencode_provider"]),
        shared_openai_account=str(codex_raw["shared_openai_account"]),
    )
    oc_routes = {
        str(provider): (str(row["agent"]), str(row["account"]))
        for provider, row in est["opencode_credit_routes"].items()
    }
    pool_accounts = {
        str(agent): {
            str(label): frozenset(str(name) for name in recorded)
            for label, recorded in labels.items()
        }
        for agent, labels in est["credit_pool_accounts"].items()
    }
    return _ModelPricesSnapshot(
        cache_key=cache_key,
        fingerprint=fingerprint,
        by_name=by_name,
        claude_speed={str(k): _dec(v) for k, v in mult["speed"].items()},
        claude_geo={str(k): _dec(v) for k, v in mult["geo"].items()},
        reserve_usd={mode: _dec(amount) for mode, amount in est["reserve_usd"].items()},
        codex_grant_date=str(est["codex_grant_date"]),
        codex_alert_fraction=_dec(est["codex_alert_fraction"]),
        gemini_alert_fraction=_dec(est["gemini_alert_fraction"]),
        codex_route=codex_route,
        opencode_credit_routes=oc_routes,
        credit_pool_accounts=pool_accounts,
    )


@dataclass(frozen=True)
class _OpencodeModelLimit:
    context: int
    output: int


@dataclass(frozen=True)
class _ModelLimitsSnapshot:
    cache_key: tuple[Any, ...]
    fingerprint: str
    by_model: Mapping[str, _OpencodeModelLimit]


_prices_lock = threading.RLock()
_cached_prices: _ModelPricesSnapshot | None = None
_limits_lock = threading.RLock()
_cached_limits: _ModelLimitsSnapshot | None = None


def _parse_model_limits(data: Mapping[str, Any], cache_key: tuple[Any, ...]) -> _ModelLimitsSnapshot:
    by_model: dict[str, _OpencodeModelLimit] = {}
    models = data.get("models")
    if isinstance(models, Mapping):
        for model_id, raw in models.items():
            if not isinstance(raw, Mapping):
                continue
            api = raw.get("opencode_api")
            limit = api.get("limit") if isinstance(api, Mapping) else None
            if not isinstance(limit, Mapping):
                continue
            context, output = limit.get("context"), limit.get("output")
            if type(context) is int and context > 0 and type(output) is int and output > 0:
                by_model[str(model_id)] = _OpencodeModelLimit(context=context, output=output)
    fingerprint = hashlib.sha256(
        json.dumps(
            {mid: [lim.context, lim.output] for mid, lim in sorted(by_model.items())},
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return _ModelLimitsSnapshot(cache_key=cache_key, fingerprint=fingerprint, by_model=by_model)


def load_opencode_model_limits(*, env: Mapping[str, str] | None = None) -> _ModelLimitsSnapshot:
    """Return the validated live ``opencode_api.limit`` map from ``lu_machinery/config/model_catalog.yaml``."""
    global _cached_limits
    directory, _ = resolve_override_dir(env=env)
    if env is None and directory is None:
        key = config_cache_key(MODEL_CATALOG_CONFIG)
        with _limits_lock:
            if _cached_limits is not None and _cached_limits.cache_key == key:
                return _cached_limits
            res = load_runtime_config(MODEL_CATALOG_CONFIG)
            snapshot = _parse_model_limits(res.data, key)
            _cached_limits = snapshot
            return snapshot
    res = load_runtime_config(MODEL_CATALOG_CONFIG, env=env)
    return _parse_model_limits(res.data, config_cache_key(MODEL_CATALOG_CONFIG, env=env))


def load_model_prices(*, env: Mapping[str, str] | None = None) -> _ModelPricesSnapshot:
    """Return the validated live snapshot of ``lu_machinery/config/model_prices.yaml``."""
    global _cached_prices
    directory, _ = resolve_override_dir(env=env)
    if env is None and directory is None:
        key = config_cache_key(MODEL_PRICES_CONFIG)
        with _prices_lock:
            if _cached_prices is not None and _cached_prices.cache_key == key:
                return _cached_prices
            res = load_runtime_config(MODEL_PRICES_CONFIG)
            snapshot = _parse_model_prices(res.data, key)
            _cached_prices = snapshot
            return snapshot
    # With an active override directory or explicit env, always go through config_layer so
    # same-millisecond edits, invalid-override retention and trust checks take effect at once.
    res = load_runtime_config(MODEL_PRICES_CONFIG, env=env)
    return _parse_model_prices(res.data, config_cache_key(MODEL_PRICES_CONFIG, env=env))


class _LiveCreditPoolAccounts(Mapping[str, Mapping[str, frozenset[str]]]):
    """Live mapping view over ``credit_estimates.credit_pool_accounts`` in ``model_prices.yaml``."""

    def _current(self) -> Mapping[str, Mapping[str, frozenset[str]]]:
        return load_model_prices().credit_pool_accounts

    def __getitem__(self, key: str) -> Mapping[str, frozenset[str]]:
        return self._current()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())


# The API-key dispatch labels whose runs draw a credit pool, per agent, and the labels their task
# records carry, read live from model_prices.yaml.
CREDIT_POOL_ACCOUNTS: Mapping[str, Mapping[str, frozenset[str]]] = _LiveCreditPoolAccounts()


@dataclass(frozen=True)
class _Reserve:
    usd: Decimal


# What one task-record file version contributes: its start, run identity and cost, or None
# when that version is no run of the metered route. Keyed by path and the version's stat stamp.
_CodexApiRun = tuple[datetime | None, tuple[str, str] | None, Decimal | _Reserve | None] | None
_Stamp = tuple[int, int, int, int, int]
# The last scan's runs by path, per meter and (tasks directory, price table fingerprint). Each scan
# publishes a new map holding only the files it saw since the grant, so vanished and rewritten
# versions leave it at once, and a price override invalidates cached run costs immediately.
_last_runs: dict[str, tuple[str, dict[str, tuple[_Stamp, _CodexApiRun]]]] = {}
# What one task-record file version adds to the credit pools: (agent, dispatch label, start, run identity,
# cost or None when it cannot be priced, cost is a lower bound), or None. Keyed by path and stat stamp.
_CreditRun = tuple[str, str, datetime, tuple[str, str], Decimal | None, bool] | None
_last_credit_runs: tuple[str, dict[str, tuple[_Stamp, _CreditRun]]] = ("", {})


def _never_started(record: Mapping[str, Any]) -> bool:
    """A setup refusal or a proven unspawned OpenCode hold spent nothing."""
    if record.get("usage") is not None:
        return False
    reason = record.get("never_started_reason")
    if isinstance(reason, str) and reason:
        return True
    if record.get("agent") == "opencode" and record.get("status") == "crashed":
        from lu_machinery.orchestration.dispatch_admission import is_unspawned_terminal_record

        return is_unspawned_terminal_record(record)
    return False


def _record_model(record: Mapping[str, Any]) -> str | None:
    model = record.get("resolved_model") if record.get("resolved_model_known") is True else record.get("model")
    return model if isinstance(model, str) and model.strip() else None


def _codex_api_run_cost(
    record: Mapping[str, Any], *, prices: _ModelPricesSnapshot | None = None,
) -> Decimal | None:
    usage = record.get("usage")
    if _never_started(record):
        return Decimal(0)
    if not isinstance(usage, dict):
        return None
    snap = load_model_prices() if prices is None else prices
    entry = snap.lookup(_record_model(record))
    if entry is None or entry.cached_input is None:
        return None
    tokens = tuple(usage.get(key) for key in _CODEX_API_TOKENS)
    if any(type(count) is not int or not 0 <= count < 2**53 for count in tokens):
        return None
    total_input, cached_input, output = cast("tuple[int, int, int]", tokens)
    if cached_input > total_input:
        return None
    return (
        (total_input - cached_input) * entry.input
        + cached_input * entry.cached_input
        + output * entry.output
    ) / 1_000_000


def _token_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


def _opencode_step_cost(
    step: object,
    rates: _StepRates,
    long_tier: _LongContextTier | None = None,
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
    if total_input + output + reasoning == 0:
        return None  # all-zero usage (e.g. OpenCode truncated stream fallback) is unmeasured, never USD 0
    active = long_tier.rates if long_tier is not None and total_input > long_tier.threshold_input_tokens else rates
    # Gemini bills cache writes at the input rate (cache_write is None); OpenAI bills them at a separate rate.
    cache_write_rate = active.input if active.cache_write is None else active.cache_write
    cost = (
        uncached * active.input
        + cache_write * cache_write_rate
        + cache_read * active.cached_input
        + (output + reasoning) * active.output
    ) / 1_000_000
    return cost, total_input


def _tier_max_step_cost(rates: _StepRates, max_input: int, max_output: int) -> Decimal:
    cache_write_rate = rates.input if rates.cache_write is None else rates.cache_write
    max_input_rate = max(rates.input, rates.cached_input, cache_write_rate)
    return (max_input * max_input_rate + max_output * rates.output) / 1_000_000


def _opencode_max_step_cost(
    rates: _StepRates,
    long_tier: _LongContextTier | None,
    limit: _OpencodeModelLimit,
) -> Decimal:
    """Upper bound on one OpenCode request from the model's catalog limits and price table.

    Every input token up to ``limit.context`` is priced at the highest input-side rate (uncached
    input, cached read, or cache write), and output plus reasoning is bounded by ``limit.output``.
    When ``limit.context`` exceeds a configured ``long_context`` threshold, both tiers are evaluated
    and the larger ceiling is returned.
    """
    std_input = min(limit.context, long_tier.threshold_input_tokens) if long_tier is not None else limit.context
    ceiling = _tier_max_step_cost(rates, std_input, limit.output)
    if long_tier is not None and limit.context > long_tier.threshold_input_tokens:
        ceiling = max(ceiling, _tier_max_step_cost(long_tier.rates, limit.context, limit.output))
    return ceiling


def _is_bounded_provider_failure(record: Mapping[str, Any]) -> bool:
    """Whether an OpenCode record is a provider terminal failure whose finished steps are intact.

    Matches both a failed run (``status == "failed"``) and a provider failure promoted to ``done`` by
    merged delivery (which preserves ``provider_terminal_failure=True`` and
    ``provider_terminal_status="failed"``). Excludes killed runs (``kill_reason`` set, e.g. OOM or
    runaway), where buffered output may have lost finished ``step_finish`` events.
    """
    return (
        record.get("status") in ("failed", "done")
        and record.get("provider_terminal_failure") is True
        and record.get("provider_terminal_status") == "failed"
        and record.get("kill_reason") is None
    )


def _split_opencode_step_usage(steps: object) -> tuple[list[dict[str, Any]], int | None] | None:
    """Split ``record["step_usage"]`` into ``(measured_step_dicts, recorded_unmeasured_requests)``.

    Returns ``None`` if ``steps`` is not a list, contains duplicate/malformed accounting markers,
    or holds no step entries.
    """
    if not isinstance(steps, list) or not steps:
        return None
    measured: list[dict[str, Any]] = []
    recorded_unmeasured: int | None = None
    for item in steps:
        if not isinstance(item, dict):
            return None
        if "unmeasured_requests" in item:
            if recorded_unmeasured is not None or set(item) != {"unmeasured_requests"}:
                return None
            count = _token_count(item["unmeasured_requests"])
            if count is None:
                return None
            recorded_unmeasured = count
        else:
            measured.append(item)
    return (measured, recorded_unmeasured) if measured else None


def _is_pre_cutoff_legacy_record(record: Mapping[str, Any]) -> bool:
    """Whether a settled record finished strictly before the fixed pre-repair exception cut-off."""
    started = parse_utc_timestamp(record.get("started_at"))
    finished = parse_utc_timestamp(record.get("finished_at"))
    return (
        started is not None
        and finished is not None
        and started <= finished
        and finished < _LEGACY_OPENCODE_429_CUTOFF
    )


def _opencode_stdout_log_path(record: Mapping[str, Any], *, tasks_dir: Path | None) -> Path | None:
    """Locate the task's retained stdout log from ``log_paths`` or (for projected records) ``tasks_dir/logs``."""
    if "log_paths" in record:
        logs = record.get("log_paths")
        stdout = logs.get("stdout") if isinstance(logs, Mapping) else None
        if not isinstance(stdout, str) or not stdout or not Path(stdout).is_absolute():
            return None
        return Path(stdout)
    if tasks_dir is None:
        return None
    task_id = record.get("task_id")
    if (
        not isinstance(task_id, str)
        or not task_id
        or "/" in task_id
        or "\\" in task_id
        or "\x00" in task_id
        or task_id in {".", ".."}
    ):
        return None
    return tasks_dir / "logs" / f"{task_id}.stdout.log"


def _uses_legacy_opencode_stdout_audit(record: Mapping[str, Any] | None) -> bool:
    """Whether pricing ``record`` inspects an external stdout log that may change independently of the JSON."""
    if not record or record.get("agent") != "opencode" or not _is_bounded_provider_failure(record):
        return False
    if not _is_pre_cutoff_legacy_record(record):
        return False
    split = _split_opencode_step_usage(record.get("step_usage"))
    return split is not None and split[1] is None


def _audit_legacy_opencode_429_stdout(
    record: Mapping[str, Any],
    measured_steps: list[dict[str, Any]],
    *,
    tasks_dir: Path | None,
) -> bool:
    """Verify the time-bounded legacy exception for a pre-repair OpenCode 429 failure.

    Only records settled before ``_LEGACY_OPENCODE_429_CUTOFF`` (2027-01-02T12:00Z) without a
    recorded ``unmeasured_requests`` marker qualify, and only when the retained stdout log is intact,
    belongs to a single session, has equal started/finished non-zero steps matching ``step_usage``
    and ``usage``, and ends with a single terminal HTTP 429 ``APIError`` event.
    """
    from lu_machinery.common import task_log_io
    from lu_machinery.dispatcher.providers.opencode import parse_stream_accounting

    if not _is_pre_cutoff_legacy_record(record):
        return False
    log_path = _opencode_stdout_log_path(record, tasks_dir=tasks_dir)
    if log_path is None:
        return False
    try:
        raw, truncated = task_log_io.read_task_log_bytes(
            log_path,
            max_bytes=_MAX_OPENCODE_STDOUT_LOG_BYTES,
            allow_truncate=False,
            not_before=task_log_io.run_not_before(record),
        )
    except (OSError, ValueError):
        return False
    if truncated or not raw or not raw.endswith(b"\n"):
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    rc_raw = record.get("returncode")
    returncode = rc_raw if type(rc_raw) is int else 1
    _, accounting = parse_stream_accounting(text, returncode=returncode)
    return (
        accounting.truncated_json_lines == 0
        and accounting.single_stdout_session
        and accounting.started_steps == accounting.finished_steps == len(measured_steps)
        and accounting.unmeasured_finish_steps == 0
        and list(accounting.measured_steps) == measured_steps
        and accounting.usage == record.get("usage")
        and accounting.terminal_429
    )


def _opencode_api_run_cost(
    record: Mapping[str, Any],
    entry: _ModelPrice,
    rates: _StepRates,
    *,
    long_tier: _LongContextTier | None = None,
    limits: _ModelLimitsSnapshot | None = None,
    tasks_dir: Path | None = None,
) -> Decimal | None:
    """Price one OpenCode API credit run from per-step usage, or safe flat usage for clean ``done`` runs.

    A clean ``done`` run's usage is complete unless its ``step_usage`` records unmeasured requests
    (such as a dropped stream or retry). A provider terminal failure that recorded non-zero
    ``step_usage`` and a proven ``unmeasured_requests`` count ``N`` (derived from OpenCode's
    ``--print-logs --log-level INFO`` stderr and stdout JSONL in ``opencode.parse``, counting every
    ``message=stream`` attempt without non-zero ``step_finish`` tokens regardless of error label)
    counts with a proven upper bound: the list price of the finished steps plus ``max(1, N)`` times
    the maximum possible price of one unfinished request. As an explicit time-bounded exception for
    records settled before 2027-01-02T12:00Z (before ``--print-logs`` was enabled), a provider
    terminal failure without ``unmeasured_requests`` whose retained stdout log proves equal
    started/finished steps and a terminal HTTP 429 counts with the ceiling of two unfinished
    requests. Any other failed run—no recorded steps, missing/invalid proof, post-cutoff without
    stderr proof, unpriceable or all-zero steps, missing catalog limits, or a crash, timeout, or
    kill—returns ``None`` so dispatch refuses.
    """
    clean_done = (
        record.get("status") == "done"
        and record.get("provider_terminal_failure") is False
        and "provider_terminal_status" not in record
    )
    bounded_failure = False if clean_done else _is_bounded_provider_failure(record)
    if not clean_done and not bounded_failure:
        return None
    usage = record.get("usage")
    if not isinstance(usage, dict):
        return None
    steps = record.get("step_usage")
    if steps is not None:
        split = _split_opencode_step_usage(steps)
        if split is None:
            return None
        measured_steps, unmeasured = split
        total = Decimal(0)
        for step in measured_steps:
            priced = _opencode_step_cost(step, rates, long_tier)
            if priced is None:
                return None
            total += priced[0]
        if clean_done:
            return None if unmeasured not in (None, 0) else total
        snap_limits = load_opencode_model_limits() if limits is None else limits
        limit = snap_limits.by_model.get(entry.model_id)
        if limit is None:
            return None
        max_step = _opencode_max_step_cost(rates, long_tier, limit)
        if unmeasured is not None:
            return total + max(1, unmeasured) * max_step
        if _audit_legacy_opencode_429_stdout(record, measured_steps, tasks_dir=tasks_dir):
            return total + _LEGACY_OPENCODE_429_UNMEASURED_MULTIPLIER * max_step
        return None
    if bounded_failure:
        return None
    flat = _opencode_step_cost(usage, rates)
    if flat is None:
        return None
    if long_tier is not None and flat[1] > long_tier.threshold_input_tokens:
        return None  # summed totals above the per-request threshold cannot establish which requests crossed it
    return flat[0]


def _gemini_api_run_cost(
    record: Mapping[str, Any],
    *,
    prices: _ModelPricesSnapshot | None = None,
    limits: _ModelLimitsSnapshot | None = None,
    tasks_dir: Path | None = None,
) -> Decimal | None:
    if _never_started(record):
        return Decimal(0)
    snap = load_model_prices() if prices is None else prices
    model = _record_model(record)
    if model is None:
        provider = record.get("provider")
        model = opencode_settings()["models"].get(provider) if isinstance(provider, str) else None
    entry = snap.lookup(model)
    if entry is None or entry.cached_input is None:
        return None
    rates = _StepRates(
        input=entry.input,
        cached_input=entry.cached_input,
        output=entry.output,
        cache_write=entry.cache_write,
    )
    return _opencode_api_run_cost(record, entry, rates, long_tier=None, limits=limits, tasks_dir=tasks_dir)


def _openai_api_run_cost(
    record: Mapping[str, Any],
    *,
    prices: _ModelPricesSnapshot | None = None,
    limits: _ModelLimitsSnapshot | None = None,
    tasks_dir: Path | None = None,
) -> Decimal | None:
    """Price an OpenCode OpenAI API run per request (step) before summing, honoring long-context tiers.

    When ``step_usage`` is recorded, each request is priced against the model's configured context threshold.
    Provider terminal failures with recorded non-zero ``step_usage`` and a proven ``unmeasured_requests``
    count ``N`` add ``max(1, N)`` worst-case unfinished requests from the model's catalog limits and price
    table; pre-2027-01-02T12:00Z legacy 429 records proven by their retained stdout log add two. Historical
    ``done`` records carrying only summed ``usage`` are priced only when total input is at or below that
    threshold; otherwise they return ``None`` (incomplete/unpriced) rather than undercounting spend.
    """
    if _never_started(record):
        return Decimal(0)
    snap = load_model_prices() if prices is None else prices
    entry = snap.lookup(_record_model(record))
    if entry is None or entry.cached_input is None or entry.cache_write is None:
        return None
    rates = _StepRates(
        input=entry.input,
        cached_input=entry.cached_input,
        output=entry.output,
        cache_write=entry.cache_write,
    )
    return _opencode_api_run_cost(
        record, entry, rates, long_tier=entry.long_context, limits=limits, tasks_dir=tasks_dir,
    )


def _metered_run(
    path: Path, record: Mapping[str, Any], cost: Decimal | None, prices: _ModelPricesSnapshot,
) -> _CodexApiRun:
    started = parse_utc_timestamp(record.get("started_at"))
    if started is None:
        return None, None, None
    # Restore and archive can expose the same run twice. Re-dispatch of a
    # task ID has a separate nonce and must still count as another run.
    run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
    mode = record.get("mode")
    status = record.get("status")
    if (cost is None and isinstance(status, str) and status in ACTIVE and record.get("usage") is None
            and record.get("finished_at") is None and isinstance(mode, str) and mode in prices.reserve_usd):
        return started, run, _Reserve(prices.reserve_usd[mode])
    return started, run, cost


def _codex_api_run(
    path: Path,
    record: Mapping[str, Any] | None,
    *,
    prices: _ModelPricesSnapshot | None = None,
    limits: _ModelLimitsSnapshot | None = None,
    tasks_dir: Path | None = None,
) -> _CodexApiRun:
    """The run one record version contributes to account a's OpenAI API credit estimate, or None."""
    if not record:
        return None
    snap = load_model_prices() if prices is None else prices
    route = snap.codex_route
    if record.get("agent") == route.agent and record.get("codex_account") in route.recorded_accounts:
        return _metered_run(path, record, _codex_api_run_cost(record, prices=snap), snap)
    if record.get("agent") == "opencode" and record.get("provider") == route.shared_opencode_provider:
        return _metered_run(
            path, record, _openai_api_run_cost(record, prices=snap, limits=limits, tasks_dir=tasks_dir), snap,
        )
    return None


def _credit_row(source: str, price_date: str | None, now: datetime) -> dict[str, Any]:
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
    alert_fraction: Decimal, price_fingerprint: str,
    run_of: Callable[[Path, Mapping[str, Any] | None], _CodexApiRun],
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
    total = today = reserved = Decimal(0)
    unknown = unknown_today = read_errors = 0
    seen: set[tuple[str, str]] = set()

    def note_read_error(_path: Path, _error: OSError) -> None:
        nonlocal read_errors
        read_errors += 1

    def count(metered: _CodexApiRun) -> None:
        nonlocal total, today, reserved, unknown, unknown_today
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
        if isinstance(cost, _Reserve):
            reserved += cost.usd
        elif cost is None:
            unknown += 1
            unknown_today += int(is_today)
        else:
            total += cost
            if is_today:
                today += cost

    live = [] if always_read is None else [(os.fspath(path), run_of(path, record)) for path, record in always_read()]

    directory_key = f"{os.fspath(tasks_dir)}\0{price_fingerprint}"
    last = _last_runs.get(meter)
    previous = last[1] if last is not None and last[0] == directory_key else {}
    current: dict[str, tuple[_Stamp, _CodexApiRun]] = {}
    scanned: set[str] = set()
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
                cacheable = True
            else:
                record = read_monitor_task(path, tasks_dir=tasks_dir)
                metered = run_of(path, record)
                cacheable = not _uses_legacy_opencode_stdout_audit(record)
        except (OSError, ValueError):
            read_errors += 1
            continue
        scanned.add(key)
        if cacheable:
            current[key] = (stamp, metered)
        count(metered)
    for key, metered in live:
        if key not in scanned:  # a version the scan skipped as written before ``since``, or settled after it passed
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
        estimated_remaining_usd=None if incomplete else float(max(Decimal(0), budget - total - reserved)),
        unpriced_runs=unknown,
        unreadable_records=read_errors,
    )
    return row


def _price_date_for_model(prices: _ModelPricesSnapshot, model: str | None) -> str | None:
    entry = prices.lookup(model)
    return None if entry is None else entry.date


def codex_api_credit_estimate(
    tasks_dir: Path, *, now: datetime, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Estimate from dispatch records, assigning each run to its UTC start date."""
    env = os.environ if environ is None else environ
    now = now.astimezone(UTC)
    prices = load_model_prices()
    limits = load_opencode_model_limits()
    price_date = _price_date_for_model(prices, agent_default_model(prices.codex_route.agent))
    row = _credit_row(CODEX_API_ESTIMATE_SOURCE, price_date, now)
    try:
        budget = load_codex_account_binding(environ=env).budget_usd
    except CodexAccountRefused:
        row["balance_probe_state"] = "binding_unavailable"
        return row
    if not 0 < budget <= Decimal("1e15"):  # not-a-parameter: numeric ceiling for finite JSON float conversion
        row["balance_probe_state"] = "invalid_credit_settings"
        return row
    row["reference_budget_usd"] = float(budget)
    try:
        grant = date.fromisoformat(env.get("LU_CODEX_API_CREDIT_GRANTED_ON", prices.codex_grant_date))
        raw_fraction = env.get("LU_CODEX_API_CREDIT_ALERT_FRACTION")
        alert_fraction = prices.codex_alert_fraction if raw_fraction is None else Decimal(raw_fraction)
    except (ValueError, InvalidOperation):
        row["balance_probe_state"] = "invalid_credit_settings"
        return row
    if not alert_fraction.is_finite() or not 0 < alert_fraction < 1:
        row["balance_probe_state"] = "invalid_credit_settings"
        return row
    return _estimate_spend(
        row, "codex", tasks_dir, now=now, since=datetime.combine(grant, time.min, tzinfo=UTC),
        budget=budget, alert_fraction=alert_fraction,
        price_fingerprint=f"{prices.fingerprint}\0{limits.fingerprint}",
        run_of=lambda path, record: _codex_api_run(path, record, prices=prices, limits=limits, tasks_dir=tasks_dir),
    )


def _bound_opencode_credit_estimate(
    tasks_dir: Path,
    *,
    now: datetime,
    account: str,
    meter_prefix: str,
    price_date: str | None,
    prices: _ModelPricesSnapshot,
    limits: _ModelLimitsSnapshot,
    alert_fraction: Decimal,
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
        metered = _metered_run(path, record, cost, prices)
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
    return _estimate_spend(
        row, meter, tasks_dir, now=now, since=since,
        budget=binding.budget_usd, alert_fraction=alert_fraction,
        price_fingerprint=f"{prices.fingerprint}\0{limits.fingerprint}",
        run_of=run_of, always_read=lambda: _active_records(tasks_dir),
    )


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
    spawn-time check, which charges the incoming reserve separately. Live reserves reduce the available
    balance without adding to reported spend. Missing settlement usage still makes the estimate incomplete.
    """
    from lu_machinery.dispatcher.providers.opencode import GEMINI_ENDPOINTS, gemini_api_binding

    prices = load_model_prices()
    limits = load_opencode_model_limits()
    endpoints = [name for name, label in GEMINI_ENDPOINTS.items() if label == account]
    if len(endpoints) != 1:
        row = _credit_row(GEMINI_API_ESTIMATE_SOURCE, None, now.astimezone(UTC))
        row["balance_probe_state"] = "binding_unavailable"
        return row
    target = endpoints[0]
    price_date = _price_date_for_model(prices, opencode_settings()["models"].get(target))

    def match_cost(record: Mapping[str, Any]) -> tuple[bool, Decimal | None]:
        if record.get("agent") == "opencode" and record.get("provider") == target:
            return True, _gemini_api_run_cost(record, prices=prices, limits=limits, tasks_dir=tasks_dir)
        return False, None

    return _bound_opencode_credit_estimate(
        tasks_dir, now=now, account=account, meter_prefix="gemini", price_date=price_date,
        prices=prices, limits=limits, alert_fraction=prices.gemini_alert_fraction,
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

    prices = load_model_prices()
    limits = load_opencode_model_limits()
    endpoints = [name for name, label in OPENAI_ENDPOINTS.items() if label == account]
    if len(endpoints) != 1:
        row = _credit_row(CODEX_API_ESTIMATE_SOURCE, None, now.astimezone(UTC))
        row["balance_probe_state"] = "binding_unavailable"
        return row
    target = endpoints[0]
    price_date = _price_date_for_model(prices, opencode_settings()["models"].get(target))
    route = prices.codex_route

    def match_cost(record: Mapping[str, Any]) -> tuple[bool, Decimal | None]:
        if record.get("agent") == "opencode" and record.get("provider") == target:
            return True, _openai_api_run_cost(record, prices=prices, limits=limits, tasks_dir=tasks_dir)
        if (
            account == route.shared_openai_account
            and record.get("agent") == route.agent
            and record.get("codex_account") in route.recorded_accounts
        ):
            return True, _codex_api_run_cost(record, prices=prices)
        return False, None

    return _bound_opencode_credit_estimate(
        tasks_dir, now=now, account=account, meter_prefix="openai", price_date=price_date,
        prices=prices, limits=limits, alert_fraction=prices.gemini_alert_fraction,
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


def _claude_api_run_cost(
    record: Mapping[str, Any], *, prices: _ModelPricesSnapshot | None = None,
) -> tuple[Decimal | None, bool]:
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
    snap = load_model_prices() if prices is None else prices
    entry = snap.lookup(_record_model(record))
    speed_name, geo_name = usage.get("speed", "standard"), usage.get("inference_geo", "global")
    speed = snap.claude_speed.get(speed_name) if isinstance(speed_name, str) else None
    geo = snap.claude_geo.get(geo_name) if isinstance(geo_name, str) else None
    if (
        entry is None
        or entry.cached_input is None
        or entry.cache_write_5m is None
        or entry.cache_write_1h is None
        or speed is None
        or geo is None
        or (speed != 1 and not entry.fast_mode)
    ):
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
    priced = (
        uncached * entry.input
        + write_5m * entry.cache_write_5m
        + write_1h * entry.cache_write_1h
        + read * entry.cached_input
        + output * entry.output
    )
    partial = (
        partial or "modelUsage" in usage or "total_cost_usd" in usage or record.get("status") != "done"
        or record.get("provider_terminal_failure") is True or entry.tiered_context
        or (record.get("mode") == "workspace-write" and entry.advised)
    )
    return priced * speed * geo / 1_000_000, partial


def _credit_run(
    path: Path,
    record: Mapping[str, Any] | None,
    *,
    prices: _ModelPricesSnapshot | None = None,
    limits: _ModelLimitsSnapshot | None = None,
    tasks_dir: Path | None = None,
) -> _CreditRun:
    """The settled API-key run one record version adds to a credit pool, or None."""
    if not record or record.get("status") not in TERMINAL:
        return None  # not a run, or still in flight: its usage is not final yet
    snap = load_model_prices() if prices is None else prices
    agent = record.get("agent")
    if agent == "opencode":
        provider = record.get("provider")
        started = parse_utc_timestamp(record.get("started_at"))
        mapped = snap.opencode_credit_routes.get(provider) if isinstance(provider, str) else None
        if started is None or mapped is None:
            return None
        run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
        resolved_tasks = (
            tasks_dir
            if tasks_dir is not None
            else (path.parent.parent if path.parent.name == "archive" else path.parent)
        )
        return (
            mapped[0],
            mapped[1],
            started,
            run,
            _openai_api_run_cost(record, prices=snap, limits=limits, tasks_dir=resolved_tasks),
            False,
        )
    accounts = snap.credit_pool_accounts.get(agent) if isinstance(agent, str) else None
    recorded = record.get(f"{agent}_account") if accounts else None
    label = next((label for label, names in (accounts or {}).items()
                  if isinstance(recorded, str) and recorded in names), None)
    started = parse_utc_timestamp(record.get("started_at"))
    if label is None or started is None:
        return None  # another route, or a settled run that never started and spent nothing
    run = (str(record.get("task_id") or path.stem), str(record.get("run_nonce") or started.isoformat()))
    if agent == "claude":
        cost, partial = _claude_api_run_cost(record, prices=snap)
        return agent, label, started, run, cost, partial
    return cast(str, agent), label, started, run, _codex_api_run_cost(record, prices=snap), False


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
    prices = load_model_prices()
    limits = load_opencode_model_limits()
    oldest = datetime.combine(min(starts.values()), time.min, tzinfo=UTC).timestamp()
    read_errors = 0
    root_error: OSError | None = None

    def note_read_error(path: Path, error: OSError) -> None:
        nonlocal read_errors, root_error
        read_errors += 1
        if path == tasks_dir:
            root_error = error

    directory_key = f"{os.fspath(tasks_dir)}\0{prices.fingerprint}\0{limits.fingerprint}"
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
            if known is not None and known[0] == stamp:
                credit_run = known[1]
                cacheable = True
            else:
                record = read_monitor_task(path, tasks_dir=tasks_dir)
                credit_run = _credit_run(path, record, prices=prices, limits=limits, tasks_dir=tasks_dir)
                cacheable = not _uses_legacy_opencode_stdout_audit(record)
        except (OSError, ValueError):
            read_errors += 1
            continue
        if cacheable:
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
    config = (budgets if budgets is not None else load_prepaid_budgets()).get(lane)
    if not isinstance(config, Mapping):
        raise KeyError(f"agent_budgets.yaml: missing prepaid budget section for lane {lane!r}")
    for key in ("near_cap_usd", "warm_usd"):
        if key not in config:
            raise KeyError(f"agent_budgets.yaml: missing {lane}.{key}")
    if remaining <= 0 or remaining < float(config["near_cap_usd"]):
        return "near_cap"
    if remaining < float(config["warm_usd"]):
        return "warm"
    return "cool"
