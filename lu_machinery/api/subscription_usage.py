"""First-party subscription usage probes for routing-budget capacity checks.

Native HTTP/credential probes replace the retired CodexBar CLI subprocess path.
Provides background-threaded asynchronous caching of provider dashboard metrics.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import io
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from lu_machinery import state_paths
from lu_machinery.agent_runtime.adapters.cursor import (
    probe_cursor_login,
    probe_cursor_provider_windows,
)
from lu_machinery.agent_runtime.agy_accounts import (
    AgyAccountRefused,
    agy_account_env,
    agy_accounts_configured,
    default_state_projected,
)
from lu_machinery.agent_runtime.codex_accounts import (
    CODEX_SUBSCRIPTION_ACCOUNTS,
    DEFAULT_CODEX_ACCOUNT,
)
from lu_machinery.api.state_helpers import cache_get_with_age, cache_invalidate, cache_set
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError, primary_root, state_root
from lu_machinery.common.task_store_paths import CollectorTaskBatch, tasks_dir
from lu_machinery.fleet.credit_lane import SUBSCRIPTION_NEAR_CAP_USED_PCT
from lu_machinery.fleet.prepaid_status import codex_api_credit_estimate
from lu_machinery.orchestration.backup_failure_alert import AlertError, fleet_comms_publisher

# Public diagnostic marker. Provider messages belong only in server logs.
PROVIDER_ERROR = "provider_error"

WEEKLY_WINDOW_MINUTES = 10080
# Reject monthly/long windows when no exact weekly window exists (e.g. 43200 min).
WEEKLY_WINDOW_TOLERANCE_MINUTES = 5040
PACE_TOLERANCE_PCT = 10.0
# CodexBar hides pace until enough of the window has elapsed (docs/ui.md).
PACE_MIN_EXPECTED_PCT_SESSION = 3.0
PACE_MIN_EXPECTED_PCT_WEEKLY = 1.0
# CodexBar UsagePace.stage: |delta| <= 2 is on_track ("On pace").
ON_PACE_BAND_PCT = 2.0
SESSION_WINDOW_MAX_MINUTES = 300
HEADROOM_DELTA_PCT = -15.0
HEADROOM_SPEED_MULTIPLIER = 1.5

# Live-measured 2026-08-04: `codexbar usage --json --provider claude` took
# ~17s end-to-end twice in a row (its own dashboard-fetch latency, not a
# hang) while codex returned in ~2s. The prior 2.0s refresh timeout
# guaranteed a false 'unavailable' classification for the claude lane on
# every fresh-refresh call — Monitor/routing then painted a healthy lane as
# capacity-unknown (routing-budget false-red). This floor covers the
# explicit in-process fresh-refresh path
# (state_router.compute_routing_budget(fresh_codexbar=True)) and the
# background scheduler. HTTP handlers never wait for this CLI.
DEFAULT_CODEXBAR_REFRESH_TIMEOUT_S = 25.0

# CodexBar snapshots are operator-facing capacity, not per-request truth.
# A row stays fresh only while its age is below the cache TTL. For a Claude
# account row with no CodexBar updatedAt, age is counted from the probe start
# (claude_account_usage.probe_account). While reads succeed, the account loop
# schedules each label independently on a start-to-start cadence of one
# interval, and the next probe replaces the row only when it finishes, so the
# age at replacement is one interval plus the part of that next probe after its
# source time. Sleeping the whole interval after the probe would add both
# probes and expire two cap-length ones (60 + 720 + 60 = 840).
# After a non-rate-limited failure, only the failed label retries on a short
# bounded exponential backoff (10 s, 20 s, ... capped at the interval) so a
# transient failure recovers before the 810 s TTL expires without probing
# healthy labels early. After ``rate_limited``, that label waits out the full
# interval hold and probes as soon as the hold expires (never skipping a second
# interval). A reading whose measured timestamp arrived late is scheduled early
# enough to renew before expiry.
# Per-account Claude probes run in parallel when due together. The CLI itself
# is capped at claude_account_usage.PROBE_TIMEOUT_S (60s); sandbox setup and
# parsing sit outside that cap and after the source time. One healthy full
# scheduler pass on 2026-11-01 took about 6s. A Claude CLI probe measured
# 2026-08-04 took about 17s. The TTL is the 12-minute interval plus the 60s cap
# plus 30s (810), which is above one interval plus one cap-length CLI probe
# (780). The 30s is the room for the work outside the CLI cap. An explicit
# CODEXBAR_CACHE_TTL_S or CODEXBAR_REFRESH_INTERVAL_S replaces its default
# exactly; the TTL default does not follow an interval override.
_CLAUDE_ACCOUNT_PROBE_BUDGET_S = 60.0
_CLAUDE_ACCOUNT_TTL_SLACK_S = 30.0
DEFAULT_CODEXBAR_REFRESH_INTERVAL_S = 720.0
DEFAULT_CODEXBAR_CACHE_TTL_S = (
    DEFAULT_CODEXBAR_REFRESH_INTERVAL_S + _CLAUDE_ACCOUNT_PROBE_BUDGET_S + _CLAUDE_ACCOUNT_TTL_SLACK_S
)

# The Cursor and prepaid API account readings are written by the same
# scheduler pass as the CodexBar lanes (_run_all_refreshes), so by default
# they stay fresh for that pass's window (_codexbar_cache_ttl_s). A shorter
# window of their own goes stale before the next pass can replace the reading.
# CURSOR_CACHE_TTL_S and API_ACCOUNT_CACHE_TTL_S still replace it exactly.# A NEED_LOGIN probe result gets a much shorter fresh-window than a healthy
# one. NEED_LOGIN routinely reflects a transient state — a CLI status race,
# an operator finishing `cursor-agent login` mid-session, or a key file
# written after the driver started — and serving it as "fresh" for the whole
# Cursor window froze the lane in NEED_LOGIN long after login/API-key access
# was actually restored. Keep this well under that window so a resolved login
# state recovers fast.
DEFAULT_CURSOR_NEED_LOGIN_CACHE_TTL_S = 30.0
CURSOR_CACHE_KEY = "cursor_lane_usage"
API_ACCOUNT_PROVIDERS: tuple[str, ...] = ("openrouter", "deepseek")

SUBSCRIPTION_PROVIDERS: tuple[str, ...] = (
    "claude",
    "codex",
    "cursor",
    "gemini",
    "grok",
)

# One Codex subscription row per account (#12692), keyed ``codex:<account>``: label
# ``sub`` is account a, ``b-sub`` is account b. Compatibility: the legacy ``codex`` key
# keeps meaning account a until slice B moves its consumers onto ``codex:a``; the two
# keys are probed once and stored together, so they can never disagree.
CODEX_ACCOUNT_USAGE_KEYS: dict[str, str] = dict(
    zip(CODEX_SUBSCRIPTION_ACCOUNTS, ("codex:a", "codex:b"), strict=True)
)
_CODEX_ACCOUNT_A_KEYS: tuple[str, ...] = ("codex", "codex:a")
_CODEX_LABEL_BY_USAGE_KEY: dict[str, str] = {
    "codex": DEFAULT_CODEX_ACCOUNT,
    **{key: label for label, key in CODEX_ACCOUNT_USAGE_KEYS.items()},
}

PROVIDER_TO_LANE = {
    "codex": "codex",
    "codex:a": "codex",
    "codex:b": "codex",
    "claude": "claude",
    "cursor": "cursor",
    "gemini": "gemini",
    "antigravity": "gemini",
    "agy": "gemini",
    "gemini:b": "gemini",
    "grok": "grok",
}

# In-memory storage for the last successfully fetched usage data (lasts the lifetime of the process)
_last_good_data: dict[str, tuple[float, dict[str, Any]]] = {}
_last_failure_data: dict[str, dict[str, Any]] = {}
_refresh_lock = threading.Lock()
_refresh_in_flight = threading.Lock()
_refresh_thread: threading.Thread | None = None
_scheduler_lock = threading.Lock()
_scheduler_stop = threading.Event()
_scheduler_thread: threading.Thread | None = None
_claude_account_scheduler_thread: threading.Thread | None = None
_claude_account_refresh_lock = threading.Lock()
_claude_account_oneshot_lock = threading.Lock()
_claude_account_oneshot_thread: threading.Thread | None = None
# Monotonic time when the last Claude-account probe batch started. The
# scheduler and an on-demand kick share it: both probe every account together.
_claude_account_probe_started_at: float | None = None
# True from scheduler start until the startup gate has looked at the persisted
# readings; an on-demand kick waits so it cannot probe ahead of the gate.
_claude_account_startup_pending = False
_last_refresh_started_at: float | None = None
_last_refresh_finished_at: float | None = None
_cursor_last_good: tuple[float, dict[str, Any]] | None = None
_cursor_refresh_lock = threading.Lock()
_cursor_refresh_thread: threading.Thread | None = None
_api_account_last_good: dict[str, tuple[float, dict[str, Any]]] = {}
_api_account_last_failure: dict[str, tuple[float, dict[str, Any]]] = {}
API_ACCOUNT_FAILURE_TTL_S = 30.0
_api_account_refresh_lock = threading.Lock()
_api_account_refresh_thread: threading.Thread | None = None


def _is_usable_capacity(data: dict[str, Any] | None) -> bool:
    """Return whether a probe supplied authoritative capacity, not merely JSON."""
    if not isinstance(data, dict):
        return False
    if data.get("status") in {"unavailable", "unknown", "need_login"}:
        return False
    if data.get("probe_state") in {"NEED_PROBE", "NEED_LOGIN"}:
        return False
    if data.get("login_state") == "NEED_LOGIN":
        return False
    weekly_used = data.get("weekly_used_pct")
    if isinstance(weekly_used, (int, float)) and not isinstance(weekly_used, bool):
        return True
    provider_windows = data.get("provider_windows")
    if isinstance(provider_windows, dict):
        auto = provider_windows.get("auto")
        if isinstance(auto, dict) and isinstance(auto.get("used_pct"), (int, float)):
            return True
    primary_used = data.get("primary_used_pct")
    return isinstance(primary_used, (int, float)) and not isinstance(primary_used, bool)


def _failure_metadata(data: dict[str, Any]) -> dict[str, Any]:
    """Keep failed-probe details separate from usable capacity observations."""
    return {
        "failure_kind": data.get("error_kind") or "unavailable",
        "failure_code": data.get("error_code"),
        "failure_message": data.get("auth_error") or "Subscription usage data unavailable",
        "last_failure_at": data.get("fetched_at") or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def _record_probe_result(provider: str, data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Persist only usable capacity; retain failures as diagnostic metadata.

    A CodexBar error is an observation about the failed probe, not a capacity
    value.  In particular, it must never replace a valid last-known-good
    sample, otherwise a single timeout turns a usable lane into unavailable.
    """
    keys = _stored_usage_keys(provider)
    if not _is_usable_capacity(data):
        if isinstance(data, dict):
            failure = _failure_metadata(data)
            for key in keys:
                _last_failure_data[key] = failure
        return None

    assert data is not None  # narrowed by _is_usable_capacity
    snapshot = dict(data)
    if provider in _CODEX_LABEL_BY_USAGE_KEY:
        # Record the early reset on the scheduled probe, even without a budget
        # reader. The budget uses this same observation when projecting inventory.
        from lu_machinery.fleet.reset_reserve import RESET_OBSERVATIONS  # noqa: PLC0415  # lazy-ok: import cycle

        pool = CODEX_ACCOUNT_USAGE_KEYS[_CODEX_LABEL_BY_USAGE_KEY[provider]]
        snapshot["reset_credits"] = RESET_OBSERVATIONS.read(
            pool, raw=snapshot.get("reset_credits"), fresh=True, used=snapshot.get("weekly_used_pct"),
            at=snapshot.get("fetched_at"), scheduled=snapshot.get("weekly_resets_at"), now=datetime.now(UTC),
        )
    observed_at = time.monotonic()
    for key in keys:
        _last_failure_data.pop(key, None)
        cache_set(f"codexbar_usage:{key}", snapshot)
        _last_good_data[key] = (observed_at, snapshot)
    return snapshot


def _stored_usage_keys(provider: str) -> tuple[str, ...]:
    """Every key one probe result is stored under: account a's two Codex keys stay one row."""
    return _CODEX_ACCOUNT_A_KEYS if provider in _CODEX_ACCOUNT_A_KEYS else (provider,)


def _with_observation_metadata(
    data: dict[str, Any],
    *,
    freshness: str,
    age_s: float | None,
    provider: str,
) -> dict[str, Any]:
    """Add a stable freshness/failure contract without changing capacity data."""
    result = dict(data)
    failure = _last_failure_data.get(provider) or {}
    result.update(
        {
            "freshness": freshness,
            "stale": freshness == "stale_last_good",
            "age_s": age_s,
            "failure_kind": failure.get("failure_kind"),
            "last_failure_at": failure.get("last_failure_at"),
            "last_failure_code": failure.get("failure_code"),
        }
    )
    return result


def _env_positive_float(name: str, default: float) -> float:
    """Read a positive finite float env override, else ``default``.

    ``inf`` would keep a reading fresh forever and ``nan`` never fresh.
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def _codexbar_refresh_timeout_s() -> float:
    """Per-provider CLI timeout floor for a blocking CodexBar refresh.

    Override via CODEXBAR_REFRESH_TIMEOUT_S (e.g. a slower box, or CI).
    Read fresh on every call so tests can monkeypatch the env var per-case.
    """
    return _env_positive_float("CODEXBAR_REFRESH_TIMEOUT_S", DEFAULT_CODEXBAR_REFRESH_TIMEOUT_S)


def _codexbar_cache_ttl_s() -> float:
    """How long a successful snapshot is labelled fresh."""
    return _env_positive_float("CODEXBAR_CACHE_TTL_S", DEFAULT_CODEXBAR_CACHE_TTL_S)


def _codexbar_refresh_interval_s() -> float:
    """Background scheduler period while reads succeed. Defaults to 12 minutes.

    The cache TTL default is that same default plus the Claude probe cap and
    30s of slack, so the two are not equal. An explicit CODEXBAR_CACHE_TTL_S
    replaces the TTL default exactly and does not grow with this interval.
    A failed Claude account probe retries on its own bounded backoff (except
    ``rate_limited``, which holds that label for one full interval).
    """
    return _env_positive_float("CODEXBAR_REFRESH_INTERVAL_S", DEFAULT_CODEXBAR_REFRESH_INTERVAL_S)


def _cursor_cache_ttl_s() -> float:
    """How long a successful Cursor native snapshot is labelled fresh; defaults to the pass window."""
    return _env_positive_float("CURSOR_CACHE_TTL_S", _codexbar_cache_ttl_s())


def _cursor_need_login_cache_ttl_s() -> float:
    """How long a cached NEED_LOGIN probe is labelled fresh before re-probing."""
    return _env_positive_float("CURSOR_NEED_LOGIN_CACHE_TTL_S", DEFAULT_CURSOR_NEED_LOGIN_CACHE_TTL_S)


def _api_account_cache_ttl_s() -> float:
    """How long a prepaid API account snapshot is labelled fresh; defaults to the pass window."""
    return _env_positive_float("API_ACCOUNT_CACHE_TTL_S", _codexbar_cache_ttl_s())


def _periodic_refresh_enabled() -> bool:
    """Start the daemon unless tests or an explicit env override disable it.

    TestClient lifespan must not spawn six CodexBar CLIs on every API test.
    ``CODEXBAR_PERIODIC_REFRESH=1`` forces it on (scheduler unit tests).
    ``CODEXBAR_PERIODIC_REFRESH=0`` forces it off.
    """
    raw = os.environ.get("CODEXBAR_PERIODIC_REFRESH")
    if raw is not None:
        return raw.strip().lower() not in {"0", "false", "off", "no"}
    return os.environ.get("PYTEST_CURRENT_TEST") is None


_suppress_on_demand_refresh = threading.local()


@contextlib.contextmanager
def suppress_on_demand_refresh() -> Iterator[None]:
    """Read provider caches without starting on-demand refresh threads in this thread."""
    depth = getattr(_suppress_on_demand_refresh, "depth", 0)
    _suppress_on_demand_refresh.depth = depth + 1
    try:
        yield
    finally:
        _suppress_on_demand_refresh.depth = depth


def _on_demand_refresh_enabled() -> bool:
    """Whether a cache miss may start a one-shot background CLI fan-out."""
    if getattr(_suppress_on_demand_refresh, "depth", 0) > 0:
        return False
    raw = os.environ.get("CODEXBAR_ON_DEMAND_REFRESH")
    if raw is not None:
        return raw.strip().lower() not in {"0", "false", "off", "no"}
    return os.environ.get("PYTEST_CURRENT_TEST") is None


def refresh_provider_usage_data(
    providers: Iterable[str], *, timeout_s: float | None = None
) -> dict[str, dict[str, Any]]:
    """Synchronously refresh selected providers in parallel for an explicit caller.

    The regular API path intentionally remains cache-only and non-blocking. This
    helper is reserved for callers, such as the dispatch budget guard, which
    explicitly need a bounded fresh verdict before acting. Claude returns
    its existing account measurement without probing or changing its age.

    timeout_s defaults to _codexbar_refresh_timeout_s() (CODEXBAR_REFRESH_TIMEOUT_S,
    25.0s) — a real CLI call, not a hang. Callers should only override this when
    they have their own measured reason to.
    """
    if timeout_s is None:
        timeout_s = _codexbar_refresh_timeout_s()
    requested = tuple(dict.fromkeys(providers))
    # ``codex`` and ``codex:a`` are one account: probe it once, store and answer both.
    unique_providers = tuple(dict.fromkeys(_stored_usage_keys(provider)[0] for provider in requested if provider != "claude"))
    refreshed: dict[str, dict[str, Any]] = {}
    if "claude" in requested:
        claude = _probe_claude_native(timeout_s=timeout_s)
        if claude["freshness"] == "fresh" and _is_usable_capacity(claude):
            refreshed["claude"] = claude
    if not unique_providers:
        return refreshed

    with ThreadPoolExecutor(max_workers=len(unique_providers)) as executor:
        futures = {
            provider: (
                executor.submit(_refresh_cursor_usage_live)
                if provider == "cursor"
                else executor.submit(fetch_provider_usage, provider, timeout_s=timeout_s)
            )
            for provider in unique_providers
        }
        for provider, future in futures.items():
            try:
                data = future.result()
            except Exception as exc:
                data = _normalize_provider_error(
                    provider,
                    {
                        "message": f"Provider refresh failed: {exc}",
                        "kind": "fetch_error",
                        "code": "FETCH_ERROR",
                    },
                )
            if (snapshot := _record_probe_result(provider, data)) is not None:
                # The explicit fresh caller may use only a confirmed capacity
                # sample. Failed probes remain available through
                # get_provider_usage_data() as diagnostic metadata.
                for key in _stored_usage_keys(provider):
                    if key in requested:
                        refreshed[key] = _with_observation_metadata(
                            snapshot,
                            freshness="fresh",
                            age_s=0.0,
                            provider=key,
                        )
    return refreshed


_PRIVATE_USAGE_ENTRY_POINTS = (
    "probe_subscription",
    "probe_api_account",
    "api_key_present",
    "prepaid_remaining_usd",
    "prove_claude_owner",
    "credential_inventory",
)
_private_usage_lock = threading.Lock()


def _private_usage() -> ModuleType | None:
    """Load the versioned private usage boundary once, including an unavailable result."""
    with _private_usage_lock:
        return _load_private_usage()


@functools.lru_cache(maxsize=1)
def _load_private_usage() -> ModuleType | None:
    name = "_lu_private_fleet_usage"
    try:
        from lu_machinery.opsec.prepublish import catalog  # noqa: PLC0415  # lazy-ok: private binding lookup

        checkout = primary_root().resolve(strict=True)
        path = checkout.parent / catalog()["infra-private"]["local_name"] / "tools/fleet_usage/usage.py"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            exec(compile(path.read_bytes(), "<private-fleet-usage>", "exec"), module.__dict__)
        version = getattr(module, "INTERFACE_VERSION", None)
        if type(version) is not int or version != 1:
            raise ValueError
        if not all(callable(getattr(module, name, None)) for name in _PRIVATE_USAGE_ENTRY_POINTS):
            raise ValueError
        return module
    except Exception:
        sys.modules.pop(name, None)
        return None


def _private_subscription(
    provider: str, *, timeout_s: float, usage_key: str | None = None, account: str | None = None
) -> dict[str, Any]:
    key = usage_key or provider
    module = _private_usage()
    if module is None:
        return _normalize_provider_error(
            key,
            {
                "message": "private usage tooling unavailable",
                "kind": "unavailable",
                "code": "PRIVATE_TOOLING_UNAVAILABLE",
            },
        )
    outcome = module.probe_subscription(provider, timeout_s=timeout_s, account=account)
    if outcome["outcome"] == "error":
        return _normalize_provider_error(key, outcome["error"])
    result = _normalize_provider_data(key, outcome["record"])
    if "product_usage" in outcome:
        result["product_usage"] = outcome["product_usage"]
    return result


def _private_api_account(provider: str, *, timeout_s: float) -> dict[str, Any]:
    module = _private_usage()
    if module is not None:
        result = module.probe_api_account(provider, timeout_s=timeout_s)
        if isinstance(result, dict):
            if result.get("auth_error"):
                # Probe text can carry credentials or paths. Log the same fixed
                # marker that replaces auth_error, never the raw string.
                logging.getLogger(__name__).warning(
                    "Provider %s account probe failed: %s", provider, PROVIDER_ERROR
                )
                result = {**result, "auth_error": PROVIDER_ERROR}
            return result
    result = _empty_openrouter_account() if provider == "openrouter" else _empty_deepseek_account()
    result["auth_error"] = PROVIDER_ERROR
    return result


def _coerce_float(value: Any) -> float | None:
    """Accept int/float and numeric strings; reject bool/empty/non-numeric/non-finite."""
    if value is None or isinstance(value, bool):
        return None
    result: float
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            result = float(stripped)
        except ValueError:
            return None
    else:
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def _empty_openrouter_account(probe_state: str = "NEED_PROBE") -> dict[str, Any]:
    return {
        "kind": "prepaid_credits",
        "probe_state": probe_state,
        "usage_usd": None,
        "usage_daily_usd": None,
        "usage_weekly_usd": None,
        "usage_monthly_usd": None,
        "limit_usd": None,
        "limit_remaining_usd": None,
        "limit_reset": None,
        "is_free_tier": False,
        "account_remaining_usd": None,
        "fetched_at": None,
    }


def _empty_deepseek_account(probe_state: str = "NEED_PROBE") -> dict[str, Any]:
    return {
        "kind": "prepaid_credits",
        "probe_state": probe_state,
        "local_only": True,
        "is_available": None,
        "currency": None,
        "total_balance": None,
        "granted_balance": None,
        "topped_up_balance": None,
        "fetched_at": None,
    }


def _probe_openrouter_native(*, timeout_s: float) -> dict[str, Any]:
    return _private_api_account("openrouter", timeout_s=timeout_s)


def _probe_deepseek_native(*, timeout_s: float) -> dict[str, Any]:
    return _private_api_account("deepseek", timeout_s=timeout_s)


_API_ACCOUNT_PROBES = {
    "openrouter": _probe_openrouter_native,
    "deepseek": _probe_deepseek_native,
}


def _api_account_cache_key(provider: str) -> str:
    return f"api_account:{provider}"


def _api_account_is_cacheable(data: dict[str, Any] | None) -> bool:
    return isinstance(data, dict) and data.get("probe_state") == "ok" and bool(data.get("fetched_at"))


def _record_api_account_result(provider: str, data: dict[str, Any] | None) -> bool:
    if not _api_account_is_cacheable(data):
        if isinstance(data, dict):
            _api_account_last_failure[provider] = (time.monotonic(), dict(data))
        return False
    assert data is not None
    snapshot = dict(data)
    _api_account_last_failure.pop(provider, None)
    cache_set(_api_account_cache_key(provider), snapshot)
    _api_account_last_good[provider] = (time.monotonic(), snapshot)
    return True


def _with_api_account_observation_metadata(
    data: dict[str, Any],
    *,
    freshness: str,
    age_s: float | None,
) -> dict[str, Any]:
    result = dict(data)
    result.update(
        {
            "freshness": freshness,
            "stale": freshness == "stale_last_good",
            "age_s": age_s,
        }
    )
    return result


def _probe_api_account_live(provider: str, *, timeout_s: float | None = None) -> dict[str, Any]:
    if timeout_s is None:
        timeout_s = _codexbar_refresh_timeout_s()
    probe = _API_ACCOUNT_PROBES.get(provider)
    if probe is None:
        empty = (
            _empty_openrouter_account("NEED_PROBE")
            if provider == "openrouter"
            else _empty_deepseek_account("NEED_PROBE")
        )
        empty["auth_error"] = f"No prepaid API probe for {provider}"
        return empty
    try:
        return probe(timeout_s=timeout_s)
    except Exception as exc:
        empty = (
            _empty_openrouter_account("NEED_PROBE")
            if provider == "openrouter"
            else _empty_deepseek_account("NEED_PROBE")
        )
        empty["fetched_at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        empty["auth_error"] = f"API account probe failed: {type(exc).__name__}"
        return empty


def refresh_api_account_data(providers: Iterable[str], *, timeout_s: float | None = None) -> dict[str, dict[str, Any]]:
    """Synchronously refresh prepaid API account snapshots for explicit callers."""
    if timeout_s is None:
        timeout_s = _codexbar_refresh_timeout_s()
    unique_providers = tuple(dict.fromkeys(providers))
    if not unique_providers:
        return {}
    refreshed: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(unique_providers)) as executor:
        futures = {
            provider: executor.submit(_probe_api_account_live, provider, timeout_s=timeout_s)
            for provider in unique_providers
        }
        for provider, future in futures.items():
            try:
                data = future.result()
            except Exception as exc:
                data = _empty_openrouter_account() if provider == "openrouter" else _empty_deepseek_account()
                data["auth_error"] = f"API account refresh failed: {type(exc).__name__}"
            _record_api_account_result(provider, data)
            refreshed[provider] = _api_account_snapshot(provider)
    return refreshed


def _refresh_api_accounts_live() -> None:
    for provider in API_ACCOUNT_PROVIDERS:
        data = _probe_api_account_live(provider)
        _record_api_account_result(provider, data)


def trigger_api_account_background_refresh() -> None:
    """Start one bounded prepaid API refresh without making an API request wait."""
    global _api_account_refresh_thread
    with _api_account_refresh_lock:
        if _api_account_refresh_thread is not None and _api_account_refresh_thread.is_alive():
            return
        _api_account_refresh_thread = threading.Thread(
            target=_refresh_api_accounts_live,
            name="api-account-refresh",
            daemon=True,
        )
        _api_account_refresh_thread.start()


def _api_account_snapshot(provider: str) -> dict[str, Any]:
    """Read observations without starting work; failures never replace good capacity."""
    failure = _api_account_last_failure.get(provider)
    cached = cache_get_with_age(_api_account_cache_key(provider), ttl=_api_account_cache_ttl_s())
    if cached is not None and _api_account_is_cacheable(cached[0]) and not failure:
        val, age = cached
        return _with_api_account_observation_metadata(val, freshness="fresh", age_s=age)
    good = _api_account_last_good.get(provider)
    if good:
        observed, val = good
        result = _with_api_account_observation_metadata(
            val,
            freshness="stale_last_good",
            age_s=time.monotonic() - observed,
        )
    else:
        val = (
            failure[1]
            if failure
            else (_empty_openrouter_account() if provider == "openrouter" else _empty_deepseek_account())
        )
        result = _with_api_account_observation_metadata(val, freshness="unavailable", age_s=None)
    if failure:
        result.update(
            {
                "failure_kind": failure[1].get("probe_state"),
                "last_failure_at": failure[1].get("fetched_at"),
            }
        )
    return result


def get_api_account_data(provider: str) -> dict[str, Any]:
    """Cache-only read with short retries for failed probes."""
    result = _api_account_snapshot(provider)
    failure = _api_account_last_failure.get(provider)
    retry_due = not failure or time.monotonic() - failure[0] >= API_ACCOUNT_FAILURE_TTL_S
    needs_retry = failure or result.get("balance_probe_state") in {"NEED_KEY", "NEED_PROBE"}
    if (
        result["freshness"] != "fresh"
        and retry_due
        and (needs_retry or not _scheduler_is_running())
        and _on_demand_refresh_enabled()
    ):
        trigger_api_account_background_refresh()
    return result


def get_api_accounts_snapshot() -> dict[str, dict[str, Any]]:
    """Return both prepaid API account objects (always present)."""
    return {provider: get_api_account_data(provider) for provider in API_ACCOUNT_PROVIDERS}


def _window_from_used_pct(used_pct: float, *, window_minutes: int, resets_at: str | None) -> dict[str, Any]:
    return {
        "windowMinutes": window_minutes,
        "usedPercent": used_pct,
        "resetsAt": _reported_resets_at(resets_at),
    }


def _probe_claude_native(*, timeout_s: float, account: str = "a", include_stale: bool = False) -> dict[str, Any]:
    """Project one account's measured sample; never make another provider request."""
    from lu_machinery.api.claude_account_usage import claude_accounts_snapshot  # noqa: PLC0415  # lazy-ok: import cycle

    row = claude_accounts_snapshot(include_provider_usage=True)[f"claude:{account}"]
    if row["status"] != "ok" and not (include_stale and row["status"] == "stale"):
        limited = row.get("reason") == "rate_limited"
        result = _normalize_provider_error(
            "claude",
            {"kind": "rate_limit" if limited else "unavailable", "code": 429 if limited else "UNAVAILABLE"},
        )
    else:
        provider_usage = row.get("provider_usage")
        if provider_usage is None:
            # Restored samples contain only the validated plan windows. Optional
            # provider extras become available on the next scheduled measurement.
            provider_usage = _normalize_provider_data(
                "claude",
                {
                    "source": "oauth",
                    "usage": {
                        key: {
                            "usedPercent": None if row[name]["left_pct"] is None else 100 - row[name]["left_pct"],
                            "resetsAt": row[name]["resets_at"],
                            "windowMinutes": minutes,
                        }
                        for key, name, minutes in (("primary", "session5h", 300), ("secondary", "weekly", 10080))
                    },
                },
            )
        result = provider_usage
    return {
        **result,
        "fetched_at": row["updated"],
        "freshness": "stale_last_good" if row["stale"] else ("fresh" if row["status"] == "ok" else "unavailable"),
        "stale": row["stale"],
        "age_s": row["age_s"],
    }


def _probe_codex_native(*, timeout_s: float, usage_key: str = "codex") -> dict[str, Any]:
    """One Codex subscription account's plan windows, labelled with that account only.

    ``usage_key`` selects the account (``codex`` and ``codex:a`` are account a,
    ``codex:b`` is account b). A failure on one account is that account's row as
    unavailable with a named reason (``error_kind``); nothing is borrowed from
    the other account. Rows and messages carry labels and numbers, never a
    token, key, email or directory.
    """
    label = _CODEX_LABEL_BY_USAGE_KEY[usage_key]
    result = _probe_codex_account(label, usage_key=usage_key, timeout_s=timeout_s)
    result["codex_account"] = label
    return result


def _probe_codex_account(label: str, *, usage_key: str, timeout_s: float) -> dict[str, Any]:
    return _private_subscription("codex", usage_key=usage_key, account=label, timeout_s=timeout_s)




def _probe_grok_native(*, timeout_s: float) -> dict[str, Any]:
    return _private_subscription("grok", timeout_s=timeout_s)


def _agy_cli_bin() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "agy"
    return str(fallback) if fallback.is_file() else None


def _agy_usage_buckets_by_window(group: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    buckets = group.get("buckets")
    if not isinstance(buckets, list):
        return out
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        window = str(bucket.get("window") or "").strip().lower()
        if window:
            out.setdefault(window, bucket)
    return out


def _used_pct_from_remaining_fraction(remaining: Any) -> float | None:
    """Accept only measured fractions within the closed unit interval."""
    if isinstance(remaining, (int, float)) and not 0.0 <= remaining <= 1.0:
        return None
    frac = _coerce_float(remaining)
    if frac is None or not 0.0 <= frac <= 1.0:
        return None
    return 100.0 - frac * 100.0


def _public_percent(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not 0.0 <= value <= 100.0:
        return None
    number = _coerce_float(value)
    return number if number is not None and 0.0 <= number <= 100.0 else None


def _public_quota_error(kind: Any, code: Any) -> tuple[str | None, str | int | None]:
    """Project diagnostics onto fixed kinds and bounded codes, never provider text."""
    if kind is None and code is None:
        return None, None
    if code in (429, "429") or kind in ("rate_limit", "ratelimit"):
        return "rate_limit", 429
    public_kind = (
        kind
        if isinstance(kind, str)
        and kind in {"provider", "fetch_error", "timeout", "unavailable", "need_login", "unsupported"}
        else "provider"
    )
    if code is None or code == "":
        return public_kind, None
    if isinstance(code, int) and not isinstance(code, bool) and 1 <= code <= 599:
        return public_kind, code
    if isinstance(code, str) and code in {
        "NO_QUOTA",
        "BAD_JSON",
        "TIMEOUT",
        "SPAWN_ERROR",
        "FETCH_ERROR",
        "NO_PROBE",
        "EMPTY",
        "NEED_LOGIN",
        "STALE_DATA",
        "PROVIDER_MISMATCH",
        "PROVIDER_ERROR",
    }:
        return public_kind, code
    return public_kind, "PROVIDER_ERROR"


# Public AGY quota view. The Gemini routing lane keeps its own record; this
# observation is the same `/usage` payload with each subscription group left
# intact. A later probe error must not keep painting the previous percentages.
_AGY_QUOTA_LOCK = threading.Lock()
_agy_quota_parsed: tuple[float, dict[str, Any]] | None = None
_agy_quota_failure: tuple[float, dict[str, Any]] | None = None
_AGY_WINDOW_SPECS: tuple[tuple[str, tuple[str, ...], int], ...] = (
    ("5h", ("5h", "five_hour", "session"), 300),
    ("weekly", ("weekly",), WEEKLY_WINDOW_MINUTES),
)


def _reset_agy_quota_observation_for_tests() -> None:
    global _agy_quota_parsed, _agy_quota_failure
    with _AGY_QUOTA_LOCK:
        _agy_quota_parsed = None
        _agy_quota_failure = None


def _agy_group_key(name: str) -> str:
    """Stable group id. Unsafe names never become the id."""
    lowered = name.lower()
    if "gemini" in lowered:
        return "gemini_models"
    if "claude" in lowered or "gpt" in lowered:
        return "claude_gpt"
    return "group"


def _agy_group_label(key: str) -> str:
    return {"gemini_models": "Gemini Models", "claude_gpt": "Claude and GPT models"}.get(key, "Quota group")


def _agy_reset_or_none(value: Any) -> str | None:
    try:
        parsed = _parse_resets_at_any(value)
    except OverflowError:
        return None
    return parsed.isoformat().replace("+00:00", "Z") if parsed is not None else None


def _agy_window_from_bucket(bucket: dict[str, Any]) -> dict[str, Any] | None:
    """One bucket. A missing fraction stays unknown and is not filled from another window."""
    raw_window = str(bucket.get("window") or "").strip().lower()
    if not any(raw_window in aliases for _, aliases, _ in _AGY_WINDOW_SPECS):
        return None
    canonical = raw_window
    minutes: int | None = None
    for name, aliases, window_minutes in _AGY_WINDOW_SPECS:
        if raw_window in aliases:
            canonical = name
            minutes = window_minutes
            break
    used = _used_pct_from_remaining_fraction(bucket.get("remaining_fraction"))
    remaining = None if used is None else max(0.0, min(100.0, 100.0 - used))
    return {
        "window": canonical,
        "used_pct": used,
        "remaining_pct": remaining,
        "resets_at": _agy_reset_or_none(bucket.get("reset_time")),
        "window_minutes": minutes,
    }


def _agy_quota_groups_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Map `agy /usage` groups onto separate quota rows.

    Gemini Models and Claude/GPT stay distinct. Credit groups are not quota.
    The first bucket for a window wins; a later bucket does not overwrite it.
    """
    command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data = command.get("data") if isinstance(command.get("data"), dict) else {}
    raw_groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    groups: list[dict[str, Any]] = []
    seen_keys: dict[str, int] = {}
    for raw in raw_groups:
        if not isinstance(raw, dict):
            continue
        raw_name = str(raw.get("name") or "")
        if "credit" in raw_name.lower():
            continue
        base = _agy_group_key(raw_name)
        seen_keys[base] = seen_keys.get(base, 0) + 1
        key = base if seen_keys[base] == 1 else f"{base}_{seen_keys[base]}"
        windows: list[dict[str, Any]] = []
        seen_windows: set[str] = set()
        buckets = raw.get("buckets") if isinstance(raw.get("buckets"), list) else []
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            parsed = _agy_window_from_bucket(bucket)
            if parsed is None or parsed["window"] in seen_windows:
                continue
            seen_windows.add(str(parsed["window"]))
            windows.append(parsed)
        groups.append({"key": key, "label": _agy_group_label(base), "windows": windows})
    return groups


def _note_agy_quota_parsed(groups: list[dict[str, Any]]) -> None:
    global _agy_quota_parsed, _agy_quota_failure
    with _AGY_QUOTA_LOCK:
        _agy_quota_parsed = (time.monotonic(), {"quota_groups": groups})
        _agy_quota_failure = None


def _note_agy_quota_failure(kind: Any, code: Any) -> None:
    global _agy_quota_failure
    kind, code = _public_quota_error(kind, code)
    with _AGY_QUOTA_LOCK:
        _agy_quota_failure = (
            time.monotonic(),
            {"error_kind": kind or "unavailable", "error_code": code},
        )


def _agy_finish_unparsed(record: dict[str, Any]) -> dict[str, Any]:
    """A probe that never returned usage JSON. Do not keep the previous percentages."""
    kind = record.get("error_kind")
    code = record.get("error_code")
    if code in {429, "429"} or kind in {"rate_limit", "ratelimit"}:
        kind = "rate_limit"
    _note_agy_quota_failure(kind, code)
    return record


def _copy_agy_groups(groups: Any) -> list[dict[str, Any]]:
    if not isinstance(groups, list):
        return []
    copied: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        windows = [dict(window) for window in group.get("windows") or [] if isinstance(window, dict)]
        copied.append({**group, "windows": windows})
    return copied


def get_agy_quota_observation() -> dict[str, Any]:
    """Latest AGY `/usage` groups, with the same fresh/stale/unavailable contract as other probes.

    A newer error or an expired snapshot does not count as a fresh quota reading.
    """
    now = time.monotonic()
    ttl = _codexbar_cache_ttl_s()
    with _AGY_QUOTA_LOCK:
        parsed = _agy_quota_parsed
        failure = _agy_quota_failure
    failure_newer = failure is not None and (parsed is None or failure[0] >= parsed[0])
    if parsed is not None and not failure_newer:
        age = now - parsed[0]
        groups = _copy_agy_groups(parsed[1].get("quota_groups"))
        freshness = "fresh" if age < ttl else "stale_last_good"
        return {
            "quota_groups": groups,
            "freshness": freshness,
            "age_s": age,
            "error_kind": None,
            "error_code": None,
        }
    if parsed is not None and failure is not None:
        return {
            "quota_groups": _copy_agy_groups(parsed[1].get("quota_groups")),
            "freshness": "stale_last_good",
            "age_s": now - parsed[0],
            "error_kind": failure[1].get("error_kind"),
            "error_code": failure[1].get("error_code"),
        }
    if failure is not None:
        return {
            "quota_groups": [],
            "freshness": "unavailable",
            "age_s": None,
            "error_kind": failure[1].get("error_kind"),
            "error_code": failure[1].get("error_code"),
        }
    return {
        "quota_groups": [],
        "freshness": "unavailable",
        "age_s": None,
        "error_kind": "unavailable",
        "error_code": None,
    }


def _probe_antigravity_native(
    *, timeout_s: float, env: dict[str, str] | None = None, public_quota: bool = True,
) -> dict[str, Any]:
    """Gemini/AGY lane uses AGY CLI ``/usage`` — not Google Cloud quota APIs.

    Prepaid HTTP API keys are only OpenRouter + DeepSeek. Subscription seats use
    native CLI/OAuth. ``retrieveUserQuotaSummary`` 403'd while ``agy /usage``
    showed healthy Gemini weekly/5h remaining.

    ``env`` runs the CLI on another AGY account's home (:func:`_probe_agy_account_b`); only the
    default account (``public_quota``) feeds the public AGY quota view.
    """
    finish = _agy_finish_unparsed if public_quota else _agy_account_unparsed
    if env is None and default_state_projected():
        # Inside AGY account b's write projection the user's AGY login is b's: a's reading would be b's usage.
        return finish(_normalize_provider_error("gemini", {
            "message": "AGY account a unavailable: agy_account_projected_state", "kind": "unavailable",
            "code": "AGY_ACCOUNT_PROJECTED_STATE"}))
    agy_bin = _agy_cli_bin()
    if not agy_bin:
        return finish(
            _normalize_provider_error(
                "gemini",
                {
                    "message": "agy CLI not found (install AGY; do not probe Google quota APIs)",
                    "kind": "need_login",
                    "code": "NEED_LOGIN",
                },
            )
        )
    try:
        # argv is the resolved AGY CLI and fixed words, never shell text; env is the account's own environment.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        completed = subprocess.run(
            [agy_bin, "--prompt", "/usage", "--output-format", "json"],  # lock-lint: ok resolved AGY CLI path
            env=env,
            capture_output=True,
            text=True,
            timeout=max(float(timeout_s), 30.0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return finish(
            _normalize_provider_error(
                "gemini",
                {"message": "agy /usage timed out", "kind": "fetch_error", "code": "TIMEOUT"},
            )
        )
    except OSError:
        return finish(
            _normalize_provider_error(
                "gemini",
                {"message": "agy /usage failed to start", "kind": "fetch_error", "code": "SPAWN_ERROR"},
            )
        )
    if completed.returncode != 0:
        # Never forward raw stdout/stderr into auth_error (routing-budget JSON);
        # CLI diagnostics can contain credentials or private content.
        return finish(
            _normalize_provider_error(
                "gemini",
                {
                    "message": f"agy /usage failed (exit {completed.returncode})",
                    "kind": "provider",
                    "code": completed.returncode,
                },
            )
        )
    try:
        payload = json_depth.loads(completed.stdout or "", max_depth=512)
    except json.JSONDecodeError:
        return finish(
            _normalize_provider_error(
                "gemini",
                {"message": "agy /usage returned non-JSON", "kind": "fetch_error", "code": "BAD_JSON"},
            )
        )
    if not isinstance(payload, dict):
        return finish(
            _normalize_provider_error(
                "gemini",
                {"message": "agy /usage JSON root is not an object", "kind": "fetch_error", "code": "BAD_JSON"},
            )
        )
    command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    for envelope in (payload, command):
        if "provider" in envelope and envelope["provider"] not in ("agy", "antigravity", "gemini"):
            return finish(
                _normalize_provider_error(
                    "gemini", {"kind": "fetch_error", "code": "PROVIDER_MISMATCH", "message": "AGY provider mismatch"}
                )
            )
        error = envelope.get("error")
        status = envelope.get("status")
        if error or (status is not None and status not in ("SUCCESS", "success", "OK", "ok")):
            error = error if isinstance(error, dict) else {}
            kind, code = _public_quota_error(
                "rate_limit" if status in ("RATE_LIMITED", "rate_limited") else error.get("kind") or "provider",
                error.get("code") or "PROVIDER_ERROR",
            )
            return finish(
                _normalize_provider_error("gemini", {"kind": kind, "code": code, "message": "AGY usage probe failed"})
            )
    # Public groups come from this same payload. Routing below still requires a
    # Gemini Models window; a sibling Claude/GPT group is not discarded here.
    if public_quota:
        _note_agy_quota_parsed(_agy_quota_groups_from_payload(payload))
    command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data = command.get("data") if isinstance(command.get("data"), dict) else {}
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    gemini_group: dict[str, Any] | None = None
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "").lower()
        if "credit" in name:
            continue
        if "gemini" in name:
            gemini_group = group
            break
    if gemini_group is None:
        return _normalize_provider_error(
            "gemini",
            {
                "message": "agy /usage missing Gemini Models group (login/session may be incomplete)",
                "kind": "need_login",
                "code": "NEED_LOGIN",
            },
        )
    claude_gpt = {"five_hour": None, "weekly": None}
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "").lower()
        if "credit" in name or ("claude" not in name and "gpt" not in name):
            continue
        buckets = _agy_usage_buckets_by_window(group)
        for key, aliases, minutes in (
            ("five_hour", ("5h", "five_hour", "session"), 300),
            ("weekly", ("weekly",), WEEKLY_WINDOW_MINUTES),
        ):
            bucket = next((buckets[k] for k in aliases if k in buckets), {})
            used = _used_pct_from_remaining_fraction(bucket.get("remaining_fraction"))
            if used is not None:
                claude_gpt[key] = _window_from_used_pct(
                    used, window_minutes=minutes, resets_at=_agy_reset_or_none(bucket.get("reset_time"))
                )
        break
    by_window = _agy_usage_buckets_by_window(gemini_group)
    five_h = by_window.get("5h") or by_window.get("five_hour") or by_window.get("session")
    weekly = by_window.get("weekly")
    primary = None
    secondary = None
    if isinstance(five_h, dict):
        used = _used_pct_from_remaining_fraction(five_h.get("remaining_fraction"))
        if used is not None:
            reset = five_h.get("reset_time")
            primary = _window_from_used_pct(
                used,
                window_minutes=300,
                resets_at=_agy_reset_or_none(reset),
            )
    if isinstance(weekly, dict):
        used = _used_pct_from_remaining_fraction(weekly.get("remaining_fraction"))
        if used is not None:
            reset = weekly.get("reset_time")
            secondary = _window_from_used_pct(
                used,
                window_minutes=WEEKLY_WINDOW_MINUTES,
                resets_at=_agy_reset_or_none(reset),
            )
    if primary is None and secondary is None:
        return _normalize_provider_error(
            "gemini",
            {
                "message": "agy /usage Gemini group had no usable 5h/weekly buckets",
                "kind": "fetch_error",
                "code": "EMPTY_BUCKETS",
            },
        )
    return _normalize_provider_data(
        "gemini",
        {
            "provider": "gemini",
            "source": "agy_cli_usage",
            "usage": {"primary": primary, "secondary": secondary, "claude_gpt_windows": claude_gpt},
        },
    )


def _agy_account_unparsed(record: dict[str, Any]) -> dict[str, Any]:
    """Account b's failed reading: its own row only, never the default account's public quota view."""
    return record


def _probe_agy_account_b(*, timeout_s: float) -> dict[str, Any]:
    """AGY account b's ``/usage``, run on its own home (agy_accounts.py); a refusal is its typed unavailable row."""
    try:
        env = agy_account_env("b", os.environ)
    except AgyAccountRefused as exc:
        kind = "need_login" if exc.code == "agy_account_not_logged_in" else "unavailable"
        result = _normalize_provider_error(
            "gemini:b", {"message": f"AGY account b unavailable: {exc.code}", "kind": kind, "code": exc.code.upper()},
        )
    else:
        result = _probe_antigravity_native(timeout_s=timeout_s, env=env, public_quota=False)
    result["agy_account"] = "b"
    return result


def _probe_glm_native(*, timeout_s: float) -> dict[str, Any]:
    return _private_subscription("glm", timeout_s=timeout_s)


def _codexbar_bin() -> str | None:
    found = shutil.which("codexbar")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "codexbar"
    return str(fallback) if fallback.is_file() else None


def _agy_public_groups(
    groups: Any,
    *,
    publish_numbers: bool,
    publish_resets: bool,
) -> list[dict[str, Any]]:
    published: list[dict[str, Any]] = []
    if not isinstance(groups, list):
        return published
    for group in groups:
        if not isinstance(group, dict):
            continue
        key = group.get("key")
        if not isinstance(key, str) or not key or len(key) > 40:
            continue
        base = next(
            (
                base
                for base in ("gemini_models", "claude_gpt", "group")
                if key == base
                or (
                    key.startswith(base + "_")
                    and key[len(base) + 1 :].isascii()
                    and key[len(base) + 1 :].isdigit()
                    and 2 <= int(key[len(base) + 1 :]) <= len(groups)
                    and key == f"{base}_{int(key[len(base) + 1 :])}"
                )
            ),
            None,
        )
        if base is None:
            continue
        label = _agy_group_label(base)
        windows: list[dict[str, Any]] = []
        for window in group.get("windows") or []:
            if not isinstance(window, dict):
                continue
            name = window.get("window")
            if name not in ("5h", "weekly"):
                continue
            used = _public_percent(window.get("used_pct")) if publish_numbers else None
            remaining = _public_percent(window.get("remaining_pct")) if publish_numbers else None
            if used is None or remaining is None:
                used = remaining = None
            resets = _agy_reset_or_none(window.get("resets_at")) if publish_resets else None
            windows.append(
                {
                    "window": name,
                    "used_pct": used,
                    "remaining_pct": remaining,
                    "resets_at": resets,
                    "window_minutes": 300 if name == "5h" else WEEKLY_WINDOW_MINUTES,
                }
            )
        published.append({"key": key, "label": label, "windows": windows})
    return published


def _agy_any_numeric_window(groups: Any) -> bool:
    if not isinstance(groups, list):
        return False
    for group in groups:
        if not isinstance(group, dict):
            continue
        for window in group.get("windows") or []:
            if isinstance(window, dict) and _public_percent(window.get("remaining_pct")) is not None:
                return True
    return False


def project_agy_for_status(record: dict[str, Any]) -> dict[str, Any]:
    """Public AGY row. Quota groups are not one interchangeable remaining percent.

    A fresh parsed payload publishes each finite ``remaining_fraction`` and that
    bucket's own reset. A bucket with no fraction stays unknown and keeps its
    reset. Stale, malformed, error, and rate-limited observations drop numbers
    and resets so an older window cannot stand in for the current one.
    """
    if not isinstance(record, dict):
        record = {}
    freshness = record.get("freshness")
    if freshness not in ("fresh", "stale_last_good", "unavailable"):
        freshness = "unavailable"
    age = record.get("age_s")
    age = age if isinstance(age, (int, float)) and _coerce_float(age) is not None and age >= 0 else None
    kind, code = _public_quota_error(
        record.get("error_kind") or record.get("failure_kind"),
        record.get("error_code") if record.get("error_code") is not None else record.get("last_failure_code"),
    )
    blocking = freshness != "fresh" or kind is not None or code is not None
    groups = _agy_public_groups(record.get("quota_groups"), publish_numbers=not blocking, publish_resets=not blocking)
    any_numeric = _agy_any_numeric_window(groups)
    if blocking:
        status = "unknown"
    elif any_numeric:
        status = "healthy"
        kind = None
        code = None
    else:
        status = "unknown"
        kind = kind or "unsupported"
        if code is None:
            code = "NO_QUOTA"
    return {
        "lane": "agy",
        "status": status,
        "remaining_pct": None,
        "headroom_pct": None,
        "resets_at": None,
        "freshness": freshness,
        "age_s": age,
        "error_kind": kind,
        "error_code": code,
        "failure_kind": kind,
        "last_failure_code": code,
        "auth_error": None,
        "quota_groups": groups,
        "codexbar": {
            "freshness": freshness,
            "age_s": age,
            "quota_groups": groups,
            "error_kind": kind,
            "error_code": code,
            "failure_kind": kind,
            "last_failure_code": code,
            "source": "agy_cli_usage",
        },
    }


_NATIVE_PROBES: dict[str, Callable[..., dict[str, Any]]] = {
    "claude": _probe_claude_native,
    "codex": _probe_codex_native,
    "codex:a": functools.partial(_probe_codex_native, usage_key="codex:a"),
    "codex:b": functools.partial(_probe_codex_native, usage_key="codex:b"),
    "grok": _probe_grok_native,
    "gemini": _probe_antigravity_native,
    "antigravity": _probe_antigravity_native,
    # AGY account b; probed only while agy_accounts.json exists (subscription_refresh_keys).
    "gemini:b": _probe_agy_account_b,
    # GLM/Z.AI is not a live subscription lane. Keep _probe_glm_native for
    # manual diagnostics; do not register it here or routing-budget ranks it.
}


def fetch_provider_usage(provider: str, *, timeout_s: float | None = None) -> dict[str, Any]:
    """Probe a subscription lane via first-party HTTP/credential paths.

    Claude reads the account scheduler's existing measurement. Other providers
    use their native probes. Missing capacity is never fabricated as 0% usage.
    """
    if timeout_s is None:
        timeout_s = _codexbar_refresh_timeout_s()
    if provider == "cursor":
        return get_cursor_lane_usage()
    probe = _NATIVE_PROBES.get(provider)
    if probe is None:
        return _normalize_provider_error(
            provider,
            {"message": f"No native probe for provider {provider}", "kind": "unavailable", "code": "NO_PROBE"},
        )
    try:
        return probe(timeout_s=timeout_s)
    except Exception as exc:
        if provider in {"gemini", "antigravity"}:
            _note_agy_quota_failure("fetch_error", "FETCH_ERROR")
        label = _CODEX_LABEL_BY_USAGE_KEY.get(provider)
        # A Codex account row names the exception type only: its text could carry a home path.
        detail = type(exc).__name__
        result = _normalize_provider_error(
            provider,
            {"message": f"Native probe failed: {detail}", "kind": "fetch_error", "code": "FETCH_ERROR"},
        )
        if label:
            result["codex_account"] = label
        if provider == "gemini:b":
            result["agy_account"] = "b"
        return result


def fetch_codexbar_usage(provider: str, *, timeout_s: float | None = None) -> dict[str, Any]:
    """Backward-compatible alias for :func:`fetch_provider_usage`."""
    return fetch_provider_usage(provider, timeout_s=timeout_s)


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _parse_resets_at_any(resets_at: str | int | float | None) -> datetime | None:
    """Parse ISO-8601 strings and epoch seconds/milliseconds.

    Codex has been observed to emit raw epoch ints for ``resetsAt`` instead of
    the usual ISO-8601 string; accept both so pace math never silently drops
    that lane. Timestamps at or before the Unix epoch (such as protobuf zero
    ``1970-01-01T00:00:00Z`` or ``0``) mean no reset was reported and return
    ``None``.
    """
    if resets_at is None or isinstance(resets_at, bool):
        return None
    parsed: datetime | None = None
    if isinstance(resets_at, (int, float)):
        try:
            ts = float(resets_at)
        except OverflowError:
            return None
        if not math.isfinite(ts) or ts <= 0:
            return None
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        try:
            parsed = datetime.fromtimestamp(ts, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(resets_at, str):
        try:
            dt_str = resets_at.strip().replace("Z", "+00:00")
            resets_at_dt = datetime.fromisoformat(dt_str)
            parsed = resets_at_dt.replace(tzinfo=UTC) if resets_at_dt.tzinfo is None else resets_at_dt.astimezone(UTC)
        except (OverflowError, TypeError, ValueError):
            return None
    if parsed is None or parsed <= _UNIX_EPOCH:
        return None
    return parsed


def _reported_resets_at(value: Any) -> Any:
    """Return ``value`` only when it parses as a real post-epoch reset instant, else ``None``."""
    return value if _parse_resets_at_any(value) is not None else None


def compute_usage_pace(
    used_pct: float,
    resets_at: str | int | float | None,
    *,
    window_minutes: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Port of CodexBar's ``UsagePace.weekly``: linear elapsed/duration rate projection.

    Returns ``None`` only when ``resets_at`` cannot be parsed, the window has
    non-positive duration, or the payload is internally inconsistent (zero
    elapsed time but nonzero usage already reported).
    """
    resets_at_dt = _parse_resets_at_any(resets_at)
    if resets_at_dt is None:
        return None
    win_mins = WEEKLY_WINDOW_MINUTES if window_minutes is None else int(window_minutes)
    if win_mins <= 0:
        return None
    duration = win_mins * 60.0
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    time_until_reset = (resets_at_dt - current_time).total_seconds()
    # CodexBar UsagePace: require 0 < timeUntilReset <= duration (hide expired /
    # out-of-window resets instead of clamping to "Expected 100% used").
    if time_until_reset <= 0 or time_until_reset > duration:
        return None
    elapsed = duration - time_until_reset
    actual = max(0.0, min(100.0, float(used_pct)))
    if elapsed == 0 and actual > 0:
        return None
    expected = max(0.0, min(100.0, (elapsed / duration) * 100.0))
    delta = actual - expected

    time_remaining = time_until_reset
    projected_remaining_usage = (actual * time_remaining / elapsed) if elapsed > 0 else 0.0
    speed_multiplier: float | None = None
    remaining_capacity = 100.0 - actual
    if remaining_capacity > 0 and projected_remaining_usage > 0:
        candidate_multiplier = remaining_capacity / projected_remaining_usage
        if math.isfinite(candidate_multiplier):
            speed_multiplier = candidate_multiplier

    eta_seconds: float | None = None
    will_last_to_reset = False
    if actual >= 100:
        eta_seconds = 0.0
    elif elapsed > 0 and actual > 0:
        rate = actual / elapsed
        if rate > 0:
            remaining = 100.0 - actual
            candidate = remaining / rate
            if candidate >= time_remaining:
                will_last_to_reset = True
            else:
                eta_seconds = candidate
    elif elapsed > 0 and actual == 0:
        will_last_to_reset = True

    abs_delta = abs(delta)
    if abs_delta <= 2:
        stage = "on_track"
    elif abs_delta <= 6:
        stage = "slightly_ahead" if delta >= 0 else "slightly_behind"
    elif abs_delta <= 12:
        stage = "ahead" if delta >= 0 else "behind"
    else:
        stage = "far_ahead" if delta >= 0 else "far_behind"

    return {
        "stage": stage,
        "delta_pct": delta,
        "expected_pct": expected,
        "actual_pct": actual,
        "burn_pct_per_hour": actual * 3600.0 / elapsed if elapsed > 0 else None,
        "eta_seconds": eta_seconds,
        "will_last_to_reset": will_last_to_reset,
        "speed_multiplier": speed_multiplier,
    }


def pace_is_visible(pace: dict[str, Any] | None, *, kind: str = "weekly") -> bool:
    """CodexBar hides pace until enough of the window has elapsed to be meaningful."""
    if pace is None:
        return False
    expected = pace.get("expected_pct")
    if isinstance(expected, bool) or not isinstance(expected, (int, float)):
        return False
    minimum = PACE_MIN_EXPECTED_PCT_SESSION if kind == "session" else PACE_MIN_EXPECTED_PCT_WEEKLY
    return bool(expected >= minimum)


def _pace_number(pace: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key not in pace:
            continue
        value = pace.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        return float(value)
    return None


def _expected_pct_from_reset(pace: dict[str, Any], *, now: datetime | None = None) -> float | None:
    """Expected used-percent from the reset instant, matching :func:`compute_usage_pace`.

    Expected percent is the elapsed fraction of the window. ``used_pct=0`` keeps
    that fraction without tripping the zero-elapsed-but-used guard. Returns
    ``None`` when the reset is missing, unparseable, or outside the window.
    """
    resets_at: str | int | float | None = None
    for key in ("weekly_resets_at", "resets_at", "resetsAt"):
        value = pace.get(key)
        if value not in (None, ""):
            resets_at = value
            break
    if resets_at is None:
        return None

    window_minutes: int | None = None
    for key in ("window_minutes", "windowMinutes"):
        value = pace.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        minutes = int(value)
        if minutes > 0:
            window_minutes = minutes
            break
    if window_minutes is None:
        windows = pace.get("windows")
        secondary = windows.get("secondary") if isinstance(windows, dict) else None
        if isinstance(secondary, dict):
            for key in ("window_minutes", "windowMinutes"):
                value = secondary.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                minutes = int(value)
                if minutes > 0:
                    window_minutes = minutes
                    break

    computed = compute_usage_pace(0.0, resets_at, window_minutes=window_minutes, now=now)
    if not isinstance(computed, dict):
        return None
    expected = computed.get("expected_pct")
    if isinstance(expected, bool) or not isinstance(expected, (int, float)):
        return None
    return float(expected)


PACE_EXPECTED_PCT_ALIASES: tuple[str, ...] = ("expected_pct", "expectedUsedPercent", "weekly_expected_pct")


def pace_expected_pct(pace: dict[str, Any] | None, *, now: datetime | None = None) -> float | None:
    """The one expected-percent reading of a pace record (#9740).

    Aliases in :data:`PACE_EXPECTED_PCT_ALIASES` order, then the reset-derived
    fallback of :func:`_expected_pct_from_reset`. Every pace consumer reads the
    expected percent here so a record carrying conflicting aliases has one meaning.
    """
    if not isinstance(pace, dict):
        return None
    expected = _pace_number(pace, *PACE_EXPECTED_PCT_ALIASES)
    if expected is None:
        expected = _expected_pct_from_reset(pace, now=now)
    return expected


def pace_is_deficit(
    pace: dict[str, Any] | None,
    *,
    kind: str = "weekly",
    now: datetime | None = None,
) -> bool | None:
    """Whether a pace reading is a routing deficit.

    ``None`` when the pace is missing, not visible, or the expected percentage
    cannot be resolved (unknown, not a deficit). ``True`` only when the pace is
    visible, the lane is projected to run out before reset, and the delta is
    more than ``ON_PACE_BAND_PCT`` ahead. ``|delta| <= 2`` is on pace.

    When ``weekly_expected_pct`` / ``expected_pct`` is missing, the expected
    percentage is resolved from ``weekly_resets_at`` and the window length the
    same way :func:`compute_usage_pace` does. Delta and ``will_last_to_reset``
    alone are not a deficit.

    Accepts a :func:`compute_usage_pace` result or a routing ``codexbar`` record
    (``weekly_pace_delta_pct`` / ``weekly_expected_pct`` / ``will_last_to_reset``).
    Does not change the raw delta or the display summary.
    """
    if not isinstance(pace, dict):
        return None
    expected = pace_expected_pct(pace, now=now)
    delta = _pace_number(pace, "delta_pct", "weekly_pace_delta_pct", "deltaPercent")
    if "will_last_to_reset" in pace:
        will_last = pace.get("will_last_to_reset")
    elif "willLastToReset" in pace:
        will_last = pace.get("willLastToReset")
    else:
        will_last = None
    if will_last is not None and not isinstance(will_last, bool):
        will_last = bool(will_last)

    if expected is not None and not pace_is_visible({"expected_pct": expected}, kind=kind):
        return None
    if delta is not None and abs(delta) <= ON_PACE_BAND_PCT:
        return False
    # A deficit requires a visible expected percent. An unresolved reset is unknown.
    if expected is not None and will_last is False and delta is not None and delta > ON_PACE_BAND_PCT:
        return True
    if will_last is True:
        return False
    return None


def _pace_duration_text(seconds: float) -> str:
    """CodexBar ``resetCountdownDescription`` rounding (ceil minutes; <1s → now)."""
    if seconds < 1:
        return "now"
    total_minutes = max(1, math.ceil(seconds / 60.0))
    days, rem_minutes = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem_minutes, 60)
    if days > 0:
        if hours > 0:
            return f"{days}d {hours}h"
        if minutes > 0:
            return f"{days}d {minutes}m"
        return f"{days}d"
    if hours > 0:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{total_minutes}m"


def _pace_left_label(pace: dict[str, Any]) -> str:
    if pace["stage"] == "on_track":
        return "On pace"
    delta_value = round(abs(pace["delta_pct"]))
    if pace["stage"] in ("slightly_ahead", "ahead", "far_ahead"):
        return f"{delta_value}% in deficit"
    return f"{delta_value}% in reserve"


def _pace_lasts_label(pace: dict[str, Any], *, show_headroom_hint: bool) -> str:
    if show_headroom_hint:
        multiplier = pace.get("speed_multiplier")
        if (
            pace["delta_pct"] < HEADROOM_DELTA_PCT
            and multiplier is not None
            and multiplier >= HEADROOM_SPEED_MULTIPLIER
        ):
            return f"Lasts until reset | {HEADROOM_SPEED_MULTIPLIER}× headroom"
    return "Lasts until reset"


def _pace_right_label(pace: dict[str, Any], *, kind: str, show_headroom_hint: bool) -> str | None:
    if pace["will_last_to_reset"]:
        return _pace_lasts_label(pace, show_headroom_hint=show_headroom_hint)
    eta = pace.get("eta_seconds")
    if eta is None:
        return None
    eta_text = _pace_duration_text(eta)
    if kind == "session":
        return "Projected empty now" if eta_text == "now" else f"Projected empty in {eta_text}"
    return "Runs out now" if eta_text == "now" else f"Runs out in {eta_text}"


def format_usage_pace_summary(
    pace: dict[str, Any],
    *,
    kind: str = "weekly",
    show_headroom_hint: bool = True,
) -> str:
    """CodexBar CLIRenderer-style summary: ``{left} | Expected {N}% used | {right}``."""
    expected = round(pace["expected_pct"])
    parts = [_pace_left_label(pace), f"Expected {expected}% used"]
    right = _pace_right_label(pace, kind=kind, show_headroom_hint=show_headroom_hint)
    if right:
        parts.append(right)
    return " | ".join(parts)


def compute_weekly_pace_delta_pct(
    used_pct: float,
    resets_at: str | int | float | None,
    *,
    window_minutes: int | None = None,
    now: datetime | None = None,
) -> float | None:
    """Clamp-style weekly delta for routing alarms (empty-host underused, etc.).

    Keeps the historical clamp-to-[0,1] elapsed fraction so callers are not
    silenced by :func:`compute_usage_pace` hide guards (expired / out-of-window).
    """
    resets_at_dt = _parse_resets_at_any(resets_at)
    if resets_at_dt is None:
        return None
    win_mins = WEEKLY_WINDOW_MINUTES if window_minutes is None else int(window_minutes)
    if win_mins <= 0:
        return None
    duration = win_mins * 60.0
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    window_start = resets_at_dt - timedelta(seconds=duration)
    elapsed = (current_time - window_start).total_seconds()
    elapsed_fraction = max(0.0, min(1.0, elapsed / duration))
    return float(used_pct) - elapsed_fraction * 100.0


def lane_is_under_weekly_pace(
    used_pct: float,
    resets_at: str,
    *,
    window_minutes: int | None = None,
    now: datetime | None = None,
    tolerance_pct: float = PACE_TOLERANCE_PCT,
) -> bool:
    delta = compute_weekly_pace_delta_pct(
        used_pct,
        resets_at,
        window_minutes=window_minutes,
        now=now,
    )
    return delta is not None and delta < -tolerance_pct


def _normalize_provider_data(provider: str, data: dict[str, Any]) -> dict[str, Any]:
    lane = PROVIDER_TO_LANE.get(provider, provider)
    usage = data.get("usage") or {}
    openai_db = data.get("openaiDashboard") or {}

    # Extract limit windows
    limit_candidates: list[dict[str, Any]] = []
    for k in ["primary", "secondary", "tertiary"]:
        val = usage.get(k)
        if isinstance(val, dict):
            limit_candidates.append(val)
    for k in ["primaryLimit", "secondaryLimit"]:
        val = openai_db.get(k)
        if isinstance(val, dict):
            limit_candidates.append(val)

    primary_win = None
    weekly_win = None

    # Identify primary (<= 5h) and weekly (7d = 10080m) limits
    for cand in limit_candidates:
        win_mins = cand.get("windowMinutes")
        if win_mins is not None and win_mins <= 300:
            primary_win = cand
            break

    for cand in limit_candidates:
        win_mins = cand.get("windowMinutes")
        if win_mins is not None and win_mins == WEEKLY_WINDOW_MINUTES:
            weekly_win = cand
            break

    # Nearest-to-weekly fallback; reject monthly/long windows far from 7d.
    if not weekly_win:
        best_dist: int | None = None
        for cand in limit_candidates:
            win_mins = cand.get("windowMinutes")
            if win_mins is None or win_mins <= 300:
                continue
            dist = abs(int(win_mins) - WEEKLY_WINDOW_MINUTES)
            if dist > WEEKLY_WINDOW_TOLERANCE_MINUTES:
                continue
            if best_dist is None or dist < best_dist:
                weekly_win = cand
                best_dist = dist

    # Absolute fallback (Claude/Codex-shaped providers).
    if not primary_win:
        primary_win = usage.get("primary") or openai_db.get("primaryLimit")
    if not weekly_win:
        weekly_win = usage.get("secondary") or openai_db.get("secondaryLimit") or primary_win

    def _used_pct(win: dict[str, Any] | None) -> float | None:
        if not isinstance(win, dict) or "usedPercent" not in win:
            return None
        # Null / non-numeric is unknown. Never coerce a missing reading to 0%.
        return _coerce_float(win.get("usedPercent"))

    def _remaining_pct(used: float | None) -> float | None:
        if used is None:
            return None
        return max(0.0, min(100.0, 100.0 - used))

    # Named windows from the provider payload.
    # Cursor Pro+ CodexBar text labels (live-verified 2026-07-21):
    #   primary   = Total  (account-level scarcity → burn/status)
    #   secondary = Auto
    #   tertiary  = API / on-demand
    # All three share the billing-cycle window (~44640 min), not 5h+weekly.
    named_primary = usage.get("primary") if isinstance(usage.get("primary"), dict) else None
    named_secondary = usage.get("secondary") if isinstance(usage.get("secondary"), dict) else None
    named_tertiary = usage.get("tertiary") if isinstance(usage.get("tertiary"), dict) else None

    cursor_window_labels: dict[str, str] | None = None
    cursor_provider_windows: dict[str, Any] | None = None
    if lane == "cursor":
        # Cursor Ultra: monthly Auto + API pools only. Do not mash Total into burn/status.
        auto_win = named_secondary
        api_win = named_tertiary
        primary_win = auto_win
        weekly_win = None
        cursor_window_labels = {
            "secondary": "Cursor Models (Auto)",
            "tertiary": "Other Models (API)",
        }
        auto_used = _used_pct(auto_win) if auto_win else _used_pct(named_secondary)
        api_used = _used_pct(api_win) if api_win else _used_pct(named_tertiary)
        resets_at = None
        if auto_win and _reported_resets_at(auto_win.get("resetsAt")):
            resets_at = auto_win.get("resetsAt")
        elif api_win and _reported_resets_at(api_win.get("resetsAt")):
            resets_at = api_win.get("resetsAt")
        elif named_primary and _reported_resets_at(named_primary.get("resetsAt")):
            resets_at = named_primary.get("resetsAt")
        cursor_provider_windows = {
            "auto": {
                "window": "monthly",
                "label": "Cursor Models (Auto)",
                "used_pct": auto_used,
                "remaining_pct": _remaining_pct(auto_used),
                "resets_at": resets_at,
                "window_minutes": (auto_win or {}).get("windowMinutes"),
            },
            "api": {
                "window": "monthly",
                "label": "Other Models (API)",
                "used_pct": api_used,
                "remaining_pct": _remaining_pct(api_used),
                "resets_at": resets_at,
                "window_minutes": (api_win or {}).get("windowMinutes"),
            },
            "grok_bot": {
                "window": "weekly",
                "label": "Grok Bot",
                "used_pct": None,
                "remaining_pct": None,
                "resets_at": None,
            },
        }

    auto_win = named_secondary if lane == "cursor" else None
    api_win = named_tertiary if lane == "cursor" else None

    primary_used_pct = _used_pct(primary_win) if primary_win else _used_pct(named_primary)
    if primary_used_pct is None:
        primary_used_pct = _used_pct(named_primary)
    if lane == "cursor" and cursor_provider_windows:
        primary_used_pct = cursor_provider_windows["auto"]["used_pct"]
        secondary_used_pct = primary_used_pct
        tertiary_used_pct = cursor_provider_windows["api"]["used_pct"]
    else:
        secondary_used_pct = _used_pct(named_secondary)
        tertiary_used_pct = _used_pct(named_tertiary)

    weekly_used_pct = _used_pct(weekly_win) if weekly_win else _used_pct(named_secondary)
    if weekly_used_pct is None:
        weekly_used_pct = _used_pct(named_secondary)
    if lane == "cursor":
        weekly_used_pct = None
    elif secondary_used_pct is None and weekly_used_pct is not None:
        secondary_used_pct = weekly_used_pct

    def _is_five_hour_window(win: dict[str, Any] | None) -> bool:
        """A session window is not a weekly reset. With no duration, the primary slot is the five-hour window."""
        if not isinstance(win, dict):
            return False
        minutes = win.get("windowMinutes")
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
            return win is primary_win
        return int(minutes) <= SESSION_WINDOW_MAX_MINUTES

    # Weekly reset comes only from a weekly window (weekly_win, else named_secondary)
    # or the Cursor Auto rule below. An unset or epoch value stays None: never the
    # five-hour reset, including when a missing weekly window was aliased onto primary_win.
    weekly_resets_at = None
    if isinstance(weekly_win, dict) and not _is_five_hour_window(weekly_win):
        weekly_resets_at = _reported_resets_at(weekly_win.get("resetsAt"))
    if not weekly_resets_at and isinstance(named_secondary, dict) and not _is_five_hour_window(named_secondary):
        weekly_resets_at = _reported_resets_at(named_secondary.get("resetsAt"))
    if lane == "cursor" and cursor_provider_windows:
        auto_resets = cursor_provider_windows["auto"].get("resets_at")
        if auto_resets:
            weekly_resets_at = auto_resets

    monthly_cap_usd = None
    monthly_used_usd = None
    provider_cost = usage.get("providerCost")
    if isinstance(provider_cost, dict):
        if "limit" in provider_cost:
            monthly_cap_usd = float(provider_cost["limit"])
        if "used" in provider_cost:
            monthly_used_usd = float(provider_cost["used"])

    # Extract pace values if available
    pace = data.get("pace") or {}
    weekly_pace = pace.get("secondary") if isinstance(pace, dict) else None

    weekly_pace_delta_pct = None
    weekly_expected_pct = None
    will_last_to_reset = None
    pace_summary = None

    def _pace_window_kind(minutes: int | None) -> str:
        if minutes is not None and int(minutes) <= SESSION_WINDOW_MAX_MINUTES:
            return "session"
        return "weekly"

    if isinstance(weekly_pace, dict):
        weekly_pace_delta_pct = weekly_pace.get("deltaPercent")
        if weekly_pace_delta_pct is not None:
            weekly_pace_delta_pct = float(weekly_pace_delta_pct)
        will_last_to_reset = weekly_pace.get("willLastToReset")
        if will_last_to_reset is not None:
            will_last_to_reset = bool(will_last_to_reset)
        # Display text stays whatever CodexBar sent, including early in the window.
        pace_summary = weekly_pace.get("summary")
        expected_raw = weekly_pace.get("expectedUsedPercent")
        if isinstance(expected_raw, (int, float)) and not isinstance(expected_raw, bool):
            weekly_expected_pct = float(expected_raw)
        payload_minutes = None
        if weekly_win and weekly_win.get("windowMinutes") is not None:
            payload_minutes = int(weekly_win["windowMinutes"])
        elif lane == "cursor" and cursor_provider_windows:
            payload_minutes = cursor_provider_windows["auto"].get("window_minutes")
            if payload_minutes is not None:
                payload_minutes = int(payload_minutes)
        pace_kind = _pace_window_kind(payload_minutes)
        visibility_pace = None
        if weekly_expected_pct is not None:
            visibility_pace = {
                "expected_pct": weekly_expected_pct,
                "delta_pct": weekly_pace_delta_pct,
                "will_last_to_reset": will_last_to_reset,
            }
        else:
            # Payload omitted expected percent. Recompute so a very early
            # willLastToReset still follows the same visibility floor.
            pace_used = primary_used_pct if lane == "cursor" else weekly_used_pct
            if weekly_resets_at and pace_used is not None:
                win_mins = payload_minutes if payload_minutes is not None else WEEKLY_WINDOW_MINUTES
                visibility_pace = compute_usage_pace(pace_used, weekly_resets_at, window_minutes=win_mins)
                if visibility_pace is not None and weekly_expected_pct is None:
                    weekly_expected_pct = visibility_pace["expected_pct"]
        if visibility_pace is not None and not pace_is_visible(visibility_pace, kind=pace_kind):
            will_last_to_reset = None
    else:
        # Fallback: derive pace from the shared CodexBar-style rate-projection formula.
        pace_used = primary_used_pct if lane == "cursor" else weekly_used_pct
        if weekly_resets_at and pace_used is not None:
            win_mins = 10080
            if weekly_win and weekly_win.get("windowMinutes") is not None:
                win_mins = int(weekly_win["windowMinutes"])
            elif lane == "cursor" and cursor_provider_windows:
                auto_resets = cursor_provider_windows["auto"].get("resets_at")
                if auto_resets:
                    weekly_resets_at = auto_resets
                win_mins = cursor_provider_windows["auto"].get("window_minutes")
                if win_mins is not None:
                    win_mins = int(win_mins)

            computed_pace = compute_usage_pace(pace_used, weekly_resets_at, window_minutes=win_mins)
            if computed_pace is not None:
                weekly_pace_delta_pct = computed_pace["delta_pct"]
                weekly_expected_pct = computed_pace["expected_pct"]
                pace_kind = _pace_window_kind(win_mins)
                # Raw delta stays. The routing bool is unknown until the pace is visible.
                if pace_is_visible(computed_pace, kind=pace_kind):
                    will_last_to_reset = computed_pace["will_last_to_reset"]
                    pace_summary = format_usage_pace_summary(computed_pace, kind=pace_kind)

    def _window_block(
        win: dict[str, Any] | None,
        used: float | None,
        *,
        label: str | None = None,
    ) -> dict[str, Any]:
        block = {
            "used_pct": used,
            "remaining_pct": _remaining_pct(used),
            "resets_at": _reported_resets_at(win.get("resetsAt")) if isinstance(win, dict) else None,
            "window_minutes": (win or {}).get("windowMinutes") if isinstance(win, dict) else None,
            "reset_description": (win or {}).get("resetDescription") if isinstance(win, dict) else None,
        }
        if label is not None:
            block["label"] = label
        return block

    labels = cursor_window_labels or {}
    result = {
        "lane": lane,
        "primary_used_pct": primary_used_pct,
        "primary_remaining_pct": _remaining_pct(primary_used_pct),
        "secondary_used_pct": secondary_used_pct,
        "secondary_remaining_pct": _remaining_pct(secondary_used_pct),
        "tertiary_used_pct": tertiary_used_pct,
        "tertiary_remaining_pct": _remaining_pct(tertiary_used_pct),
        # Back-compat weekly for Claude/Codex only; Cursor has monthly auto/api pools.
        "weekly_used_pct": weekly_used_pct,
        "weekly_remaining_pct": _remaining_pct(weekly_used_pct),
        "windows": {
            "primary": _window_block(named_primary or primary_win, primary_used_pct, label=labels.get("primary")),
            "secondary": _window_block(
                named_secondary or (auto_win if lane == "cursor" else weekly_win),
                secondary_used_pct,
                label=labels.get("secondary"),
            ),
            "tertiary": _window_block(named_tertiary or api_win, tertiary_used_pct, label=labels.get("tertiary")),
        },
        "monthly_cap_usd": monthly_cap_usd,
        "monthly_used_usd": monthly_used_usd,
        "weekly_resets_at": weekly_resets_at,
        "weekly_pace_delta_pct": weekly_pace_delta_pct,
        "weekly_expected_pct": weekly_expected_pct,
        "will_last_to_reset": will_last_to_reset,
        "pace_summary": pace_summary,
        # Same key shape as _normalize_provider_error so consumers can use
        # bracket access on either record (review-5386 F2).
        "status": "healthy",
        "auth_error": None,
        "error_kind": None,
        "error_code": None,
        "source": data.get("source") or "native_probe",
        "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    result["credit_balance"] = _coerce_float(data.get("credit_balance"))
    result["reset_credits"] = data.get("reset_credits")
    fable = usage.get("fable_weekly")
    result["fable_weekly"] = _window_block(fable, _used_pct(fable))
    third_party = usage.get("claude_gpt_windows") or {}
    result["claude_gpt_windows"] = {
        key: _window_block(third_party.get(key), _used_pct(third_party.get(key))) for key in ("five_hour", "weekly")
    }
    if cursor_provider_windows is not None:
        result["provider_windows"] = cursor_provider_windows
    return result


def _normalize_provider_error(provider: str, error: Any) -> dict[str, Any]:
    """Normalize a codexbar provider-level error object.

    The CLI can return an error instead of usage, e.g. expired Kimi credentials:
        [{"source":"auto","provider":"kimi","error":{"code":1,"message":"...","kind":"provider"}}]

    This MUST surface as unavailable with a fixed auth_error marker;
    NEVER as 0% remaining and never as a silently absent row for a subscription lane.
    Mirrors _normalize_provider_data's shape so consumers see a uniform record.
    """
    lane = PROVIDER_TO_LANE.get(provider, provider)
    message: str | None = None
    code: Any = None
    kind: str | None = None
    if isinstance(error, dict):
        message = error.get("message")
        code = error.get("code")
        kind = error.get("kind")

    if message:
        # Provider text can carry credentials or paths (CodeQL py/clear-text-logging-sensitive-data).
        # Log only the allowlisted class or code, never error.message.
        public_kind, public_code = _public_quota_error(kind, code)
        marker = (
            public_code if public_code is not None else public_kind or PROVIDER_ERROR
        )
        logging.getLogger(__name__).warning(
            "Provider %s usage probe failed: %s", provider, marker
        )

    empty_win = {
        "used_pct": None,
        "remaining_pct": None,
        "resets_at": None,
        "window_minutes": None,
        "reset_description": None,
    }
    result = {
        "lane": lane,
        "primary_used_pct": None,
        "primary_remaining_pct": None,
        "secondary_used_pct": None,
        "secondary_remaining_pct": None,
        "tertiary_used_pct": None,
        "tertiary_remaining_pct": None,
        "weekly_used_pct": None,
        "weekly_remaining_pct": None,
        "windows": {"primary": dict(empty_win), "secondary": dict(empty_win), "tertiary": dict(empty_win)},
        "monthly_cap_usd": None,
        "monthly_used_usd": None,
        "weekly_resets_at": None,
        "weekly_pace_delta_pct": None,
        "weekly_expected_pct": None,
        "will_last_to_reset": None,
        "pace_summary": None,
        "source": "native_probe",
        "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "status": "unavailable",
        "auth_error": PROVIDER_ERROR,
        "error_kind": kind or "unavailable",
        "error_code": code,
    }
    if kind == "need_login":
        result["probe_state"] = "NEED_LOGIN"
        result["login_state"] = "NEED_LOGIN"
    return result


def trigger_background_refresh() -> None:
    """Start one bounded parallel refresh without making an API request wait."""
    global _refresh_thread
    with _refresh_lock:
        if _refresh_thread is None or not _refresh_thread.is_alive():
            _refresh_thread = threading.Thread(
                target=_run_all_refreshes,
                name="codexbar-refresh",
                daemon=True,
            )
            _refresh_thread.start()
    trigger_claude_account_refresh()


def _run_all_refreshes() -> None:
    """Refresh subscription lanes other than the per-account Claude rows.

    Those rows have their own scheduler, started first. A slow or failing lane
    here must not delay or skip them. Overlapping callers no-op.
    """
    global _last_refresh_started_at, _last_refresh_finished_at
    if not _refresh_in_flight.acquire(blocking=False):
        return
    _last_refresh_started_at = time.monotonic()
    try:
        # Bounded probes are parallel. Failed probes cannot poison LKG data.
        # Runs off the HTTP request path — it shares the same realistic timeout
        # floor as the explicit fresh-refresh path (see _codexbar_refresh_timeout_s)
        # rather than the prior 2.0s, which never let the claude lane's ~17s CLI
        # probe complete.
        refresh_provider_usage_data(subscription_refresh_keys())
        _refresh_cursor_usage_live()
        _refresh_api_accounts_live()
    finally:
        _last_refresh_finished_at = time.monotonic()
        _refresh_in_flight.release()


SUBSCRIPTION_LANES_WITHOUT_CURSOR: tuple[str, ...] = tuple(p for p in SUBSCRIPTION_PROVIDERS if p != "cursor")
# The background refresh also probes every Codex subscription account under its own key.
SUBSCRIPTION_REFRESH_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys((*(p for p in SUBSCRIPTION_LANES_WITHOUT_CURSOR if p != "claude"), *CODEX_ACCOUNT_USAGE_KEYS.values()))
)


def subscription_refresh_keys() -> tuple[str, ...]:
    """``SUBSCRIPTION_REFRESH_KEYS`` plus AGY account b's own key while the fleet has two AGY accounts."""
    return (*SUBSCRIPTION_REFRESH_KEYS, "gemini:b") if agy_accounts_configured() else SUBSCRIPTION_REFRESH_KEYS


def _refresh_claude_accounts_live(*, labels: Iterable[str] | None = None) -> None:
    """The sole machinery reader for all Claude subscription accounts."""
    # The per-account module reads this module's CodexBar helpers, so a top-level import is a cycle.
    from lu_machinery.api import claude_account_usage  # noqa: PLC0415  # lazy-ok: import cycle

    claude_account_usage.refresh_claude_account_usage(labels=labels)


def _run_claude_account_refresh(*, wait: bool = False, labels: Iterable[str] | None = None) -> None:
    """Probe Claude accounts once. A non-waiting caller no-ops if one probe is in flight."""
    global _claude_account_probe_started_at
    if not _claude_account_refresh_lock.acquire(blocking=wait):
        return
    # Start-to-start, same clock as the scheduler. A caller that loses the lock
    # has not started a probe.
    _claude_account_probe_started_at = time.monotonic()
    try:
        if labels is None:
            _refresh_claude_accounts_live()
        else:
            _refresh_claude_accounts_live(labels=labels)
    finally:
        _claude_account_refresh_lock.release()


def _claude_account_probe_in_flight() -> bool:
    """True while the scheduler or an on-demand kick is inside a probe."""
    if _claude_account_refresh_lock.locked():
        return True
    thread = _claude_account_oneshot_thread
    return thread is not None and thread.is_alive()


def _claude_account_reading_past_ttl() -> bool:
    """True when a row this process probes is older than the cache TTL.

    Every subscription label belongs to the account scheduler.
    ``claude_accounts_snapshot`` only lstats and never starts a probe.
    An unknown row is not past TTL: a missing reading
    is not a stale one.
    """
    from lu_machinery.api.claude_account_usage import (  # noqa: PLC0415  # lazy-ok: import cycle
        _probe_labels,
        claude_accounts_snapshot,
        row_key,
    )

    probed = {row_key(label) for label in _probe_labels()}
    rows = claude_accounts_snapshot()
    return any(bool(row.get("stale")) for key, row in rows.items() if key in probed and isinstance(row, dict))


def trigger_claude_account_refresh() -> None:
    """Start one Claude-account probe without waiting on any other lane.

    On-demand only. The scheduler calls ``_run_claude_account_refresh`` on
    its own cadence. A kick starts a probe when the last one started more
    than the scheduler interval ago, or a probed label's reading is past the
    cache TTL, and never while a probe is already in flight. The pass probes
    the labels ``_probe_labels`` names. The account scheduler owns its cadence
    while running, so HTTP kicks never start an extra pass beside it.
    """
    global _claude_account_oneshot_thread
    with _claude_account_oneshot_lock:
        owner = _claude_account_scheduler_thread
        if owner is not None and owner.is_alive():
            return
        if _claude_account_startup_pending or _claude_account_probe_in_flight():
            return
        started = _claude_account_probe_started_at
        interval_elapsed = started is None or (time.monotonic() - started) > _codexbar_refresh_interval_s()
        if not interval_elapsed and not _claude_account_reading_past_ttl():
            return
        _claude_account_oneshot_thread = threading.Thread(
            target=_run_claude_account_refresh,
            name="claude-account-refresh",
            daemon=True,
        )
        _claude_account_oneshot_thread.start()


def _claude_account_startup_wait_s(interval_s: float) -> float | None:
    """Seconds until the first probe is due when the persisted readings are served again, else ``None``.

    A restart forgets the in-memory readings and probe clock. When every
    account's persisted reading re-proves its binding and is still fresh, it is
    served again with its own measured time (``restore_claude_account_samples``)
    and the clock is rebuilt from the oldest of them: no probe starts until one
    interval after that reading, or when it reaches the cache TTL if that comes
    first. In every other case nothing is restored and the probe runs now, so a
    row is never left unknown for longer than a probe.
    """
    global _claude_account_probe_started_at, _claude_account_startup_pending
    # The per-account module reads this module's CodexBar helpers, so a top-level import is a cycle.
    from lu_machinery.api import claude_account_usage  # noqa: PLC0415  # lazy-ok: import cycle

    try:
        age = claude_account_usage.restore_claude_account_samples()
        if age is None:
            return None
        wait_s = min(interval_s, _codexbar_cache_ttl_s()) - age
        if wait_s <= 0:
            return None
        with _claude_account_oneshot_lock:
            _claude_account_probe_started_at = time.monotonic() - age
        return wait_s
    except Exception:  # an unreadable file means probe now, as before
        return None
    finally:
        _claude_account_startup_pending = False


def _claude_account_retry_delay_s(interval_s: float, failures: int) -> float:
    """Bounded exponential retry delay after a non-rate-limited Claude probe failure.

    First retry waits at most a third of the TTL slack (10 s at the 30 s default),
    leaving room for a retry probe to finish before the 810 s TTL expires even
    after a cap-length 60 s timeout, then doubles on consecutive failures up to
    ``interval_s``. Scales with ``interval_s`` when overridden smaller.
    """
    base_s = min(_CLAUDE_ACCOUNT_TTL_SLACK_S / 3.0, interval_s / 8.0)
    shift = min(max(0, failures - 1), 30)  # not-a-parameter: cap bit shift to prevent float overflow
    return min(interval_s, base_s * (1 << shift))


def _claude_account_next_probe_at(
    label: str,
    *,
    interval_s: float,
    ttl_s: float,
    started_mono: float,
    finished_mono: float,
    finished_wall: float,
    failures: int,
) -> tuple[float, int]:
    """Return ``(next_due_monotonic, next_consecutive_failures)`` for ``label`` after a probe pass."""
    from lu_machinery.api import claude_account_usage  # noqa: PLC0415  # lazy-ok: import cycle

    source_at, failure, not_before = claude_account_usage.probe_outcome(label)
    if failure == "rate_limited":
        if not_before is not None and not_before > finished_wall:
            return finished_mono + (not_before - finished_wall), 0
        return finished_mono + interval_s, 0
    if failure is not None:
        next_failures = failures + 1
        return finished_mono + _claude_account_retry_delay_s(interval_s, next_failures), next_failures

    scheduled = started_mono + interval_s
    if source_at is None:
        return scheduled, 0
    sample_age_s = max(0.0, finished_wall - source_at)
    expires_mono = finished_mono + (ttl_s - sample_age_s)
    if expires_mono <= finished_mono:
        next_failures = failures + 1
        return finished_mono + _claude_account_retry_delay_s(interval_s, next_failures), next_failures
    margin_s = max(0.0, ttl_s - interval_s)
    probe_guard_s = min(_CLAUDE_ACCOUNT_PROBE_BUDGET_S, margin_s * (2.0 / 3.0))
    if margin_s > 0.0 and expires_mono - scheduled < probe_guard_s:
        early = expires_mono - margin_s
        if early < finished_mono + _claude_account_retry_delay_s(interval_s, 1):
            next_failures = failures + 1
            return min(scheduled, finished_mono + _claude_account_retry_delay_s(interval_s, next_failures)), next_failures
        return min(scheduled, early), 0
    return scheduled, 0


def _claude_account_periodic_loop(interval_s: float, run_immediately: bool) -> None:
    """Keep per-account Claude rows warm with per-label start-to-start scheduling.

    While reads succeed, each label's next probe starts one interval after its
    previous probe started (age at replacement is one interval plus the part of
    the next probe after its source time). After a non-rate-limited failure,
    only the failed label retries on a short bounded exponential backoff so it
    recovers before the 810 s TTL expires without probing healthy labels early.
    After ``rate_limited``, that label waits out its full-interval hold and
    probes as soon as the hold expires. A reading whose measured timestamp
    arrived late is scheduled early enough to renew before expiry. This loop
    does not share the other lanes' pass.

    The first probe is skipped when the persisted readings are served again
    (``_claude_account_startup_wait_s``); the loop then waits out the rest of
    that interval first.
    """
    from lu_machinery.api import claude_account_usage  # noqa: PLC0415  # lazy-ok: import cycle

    first_wait_s = _claude_account_startup_wait_s(interval_s) if run_immediately else interval_s
    if first_wait_s is not None and _scheduler_stop.wait(timeout=first_wait_s):
        return
    next_due: dict[str, float] = {}
    consecutive_failures: dict[str, int] = {}
    while not _scheduler_stop.is_set():
        labels = claude_account_usage._probe_labels()
        if not labels:
            if _scheduler_stop.wait(timeout=interval_s):
                return
            continue
        now_mono = time.monotonic()
        for label in labels:
            next_due.setdefault(label, now_mono)
        due = tuple(label for label in labels if next_due[label] <= now_mono)
        if due:
            started_mono = now_mono
            _run_claude_account_refresh(wait=True, labels=None if due == labels else due)
            finished_mono = time.monotonic()
            finished_wall = time.time()
            ttl_s = _codexbar_cache_ttl_s()
            for label in due:
                next_due[label], consecutive_failures[label] = _claude_account_next_probe_at(
                    label,
                    interval_s=interval_s,
                    ttl_s=ttl_s,
                    started_mono=started_mono,
                    finished_mono=finished_mono,
                    finished_wall=finished_wall,
                    failures=consecutive_failures.get(label, 0),
                )
        wait_s = min(next_due[label] for label in labels) - time.monotonic()
        if wait_s > 0 and _scheduler_stop.wait(timeout=wait_s):
            return


def _scheduler_is_running() -> bool:
    thread = _scheduler_thread
    return thread is not None and thread.is_alive()


def _check_codex_api_credit() -> None:
    try:
        reading = codex_api_credit_estimate(tasks_dir(), now=datetime.now(UTC))
        if reading["status"] != "near_cap":
            return
        # Fleet Comms deduplicates this message across refreshes and restarts.
        fleet_comms_publisher(primary_root())(
            "Estimated Codex API-credit spend crossed its configured warning threshold. "
            "See the Codex API account on the Monitor Subscriptions page.",
            f"codex-api-credit-warning:{reading['starts_on']}",
        )
    except AlertError as exc:
        logging.getLogger(__name__).warning("Codex API-credit warning delivery failed: %s", exc)
    except MachineryConfigError:
        logging.getLogger(__name__).warning("Codex API-credit warning skipped: Monitor roots unavailable")


def _periodic_loop(
    interval_s: float, run_immediately: bool, credit_batch: Callable[[], CollectorTaskBatch] | None = None,
) -> None:
    while run_immediately or not _scheduler_stop.wait(timeout=interval_s):
        run_immediately = False
        with credit_batch().use() if credit_batch else contextlib.nullcontext():
            _check_codex_api_credit()
        _run_all_refreshes()


def start_periodic_refresh(
    *, run_immediately: bool = True, task_batch: CollectorTaskBatch | None = None,
) -> None:
    """Keep CodexBar snapshots warm on a 12-minute timer.

    The account loop owns every Claude account. The independent lane loop
    refreshes the other providers without delaying Claude. Idempotent.
    No-ops when disabled (pytest, or CODEXBAR_PERIODIC_REFRESH=0).
    """
    global _scheduler_thread, _claude_account_scheduler_thread, _claude_account_startup_pending
    if not _periodic_refresh_enabled():
        return
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return
        _scheduler_stop.clear()
        _claude_account_startup_pending = run_immediately
        interval_s = _codexbar_refresh_interval_s()
        # A plain Thread does not inherit the collector's ContextVar. Hand
        # over the first batch once, without pinning its rows for the thread's life.
        def credit_batch() -> CollectorTaskBatch:
            nonlocal task_batch
            assert task_batch is not None
            current = task_batch
            task_batch = CollectorTaskBatch(current.index)
            return current

        _scheduler_thread = threading.Thread(
            target=_periodic_loop,
            args=(interval_s, run_immediately, credit_batch if task_batch is not None else None),
            name="codexbar-scheduler",
            daemon=True,
        )
        _claude_account_scheduler_thread = threading.Thread(
            target=_claude_account_periodic_loop,
            args=(interval_s, run_immediately),
            name="claude-account-scheduler",
            daemon=True,
        )
        _scheduler_thread.start()
        _claude_account_scheduler_thread.start()


def stop_periodic_refresh(*, join_timeout_s: float = 1.0) -> None:
    """Stop the background schedulers. Safe to call when they were never started."""
    global _scheduler_thread, _claude_account_scheduler_thread, _claude_account_startup_pending
    _scheduler_stop.set()
    _claude_account_startup_pending = False
    with _scheduler_lock:
        thread = _scheduler_thread
        claude_thread = _claude_account_scheduler_thread
        _scheduler_thread = None
        _claude_account_scheduler_thread = None
    if claude_thread is not None and claude_thread.is_alive():
        claude_thread.join(timeout=join_timeout_s)
    if thread is not None and thread.is_alive():
        thread.join(timeout=join_timeout_s)


def _routing_budget_state_dir() -> Path:
    path = state_paths.routing_budget_dir(state_root())
    path.mkdir(parents=True, exist_ok=True)
    return path


def _provider_lkg_path() -> Path:
    return _routing_budget_state_dir() / "provider_lkg.json"


def _read_provider_lkg() -> dict[str, Any]:
    path = _provider_lkg_path()
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_provider_lkg(data: dict[str, Any]) -> None:
    path = _provider_lkg_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def persist_provider_snapshot(lane: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Append a sanitized provider snapshot to on-disk LKG (max 8 per lane)."""
    lkg = _read_provider_lkg()
    lane_key = str(lane)
    history = lkg.get(lane_key)
    if not isinstance(history, list):
        history = []
    provider_windows = snapshot.get("provider_windows") if isinstance(snapshot.get("provider_windows"), dict) else {}
    auto = provider_windows.get("auto") if isinstance(provider_windows.get("auto"), dict) else {}
    api = provider_windows.get("api") if isinstance(provider_windows.get("api"), dict) else {}
    entry = {
        "at": snapshot.get("fetched_at") or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "source": snapshot.get("source"),
        "auto_used_pct": auto.get("used_pct", snapshot.get("primary_used_pct")),
        "api_used_pct": api.get("used_pct", snapshot.get("tertiary_used_pct")),
        "weekly_used_pct": snapshot.get("weekly_used_pct"),
    }
    history.append(entry)
    lkg[lane_key] = history[-8:]
    _write_provider_lkg(lkg)
    return compute_provider_trend(lane_key, history=lkg[lane_key])


def compute_provider_trend(lane: str, *, history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Derive simple trend/deficit/headroom hints from the last two on-disk samples."""
    rows = history if history is not None else _read_provider_lkg().get(lane, [])
    if not isinstance(rows, list) or not rows:
        return {"trend": None, "delta_auto_pct": None, "samples": 0}
    if len(rows) == 1:
        auto = rows[-1].get("auto_used_pct")
        if isinstance(auto, (int, float)):
            headroom = max(0.0, 100.0 - float(auto))
            return {
                "trend": "flat",
                "delta_auto_pct": 0.0,
                "headroom_pct": headroom,
                "deficit": float(auto) >= SUBSCRIPTION_NEAR_CAP_USED_PCT,
                "samples": 1,
            }
        weekly = rows[-1].get("weekly_used_pct")
        if isinstance(weekly, (int, float)):
            headroom = max(0.0, 100.0 - float(weekly))
            return {
                "trend": "flat",
                "delta_auto_pct": 0.0,
                "headroom_pct": headroom,
                "deficit": float(weekly) >= SUBSCRIPTION_NEAR_CAP_USED_PCT,
                "samples": 1,
            }
        return {"trend": None, "delta_auto_pct": None, "samples": 1}
    prev, cur = rows[-2], rows[-1]
    prev_auto = (
        prev.get("auto_used_pct")
        if isinstance(prev.get("auto_used_pct"), (int, float))
        else prev.get("weekly_used_pct")
    )
    cur_auto = (
        cur.get("auto_used_pct") if isinstance(cur.get("auto_used_pct"), (int, float)) else cur.get("weekly_used_pct")
    )
    if not isinstance(cur_auto, (int, float)):
        return {"trend": None, "delta_auto_pct": None, "samples": len(rows)}
    delta = float(cur_auto) - float(prev_auto or 0.0)
    trend = "up" if delta > 1.0 else "down" if delta < -1.0 else "flat"
    headroom = max(0.0, 100.0 - float(cur_auto))
    return {
        "trend": trend,
        "delta_auto_pct": round(delta, 2),
        "headroom_pct": headroom,
        "deficit": float(cur_auto) >= SUBSCRIPTION_NEAR_CAP_USED_PCT,
        "samples": len(rows),
    }


def _fetch_cursor_lane_usage_live() -> dict[str, Any]:
    """Probe Cursor login + native Auto/API pools (blocking; background/scheduler only)."""
    login = probe_cursor_login()
    if not login.get("is_authenticated"):
        return {
            **login,
            "probe_state": "NEED_LOGIN",
            "provider_windows": {
                "auto": {
                    "window": "monthly",
                    "label": "Cursor Models (Auto)",
                    "used_pct": None,
                    "remaining_pct": None,
                    "resets_at": None,
                },
                "api": {
                    "window": "monthly",
                    "label": "Other Models (API)",
                    "used_pct": None,
                    "remaining_pct": None,
                    "resets_at": None,
                },
                "grok_bot": {
                    "window": "weekly",
                    "label": "Grok Bot",
                    "used_pct": None,
                    "remaining_pct": None,
                    "resets_at": None,
                },
            },
        }

    native = probe_cursor_provider_windows()
    merged = dict(native)

    if native.get("probe_state") == "healthy" or _is_usable_capacity(merged):
        trend = persist_provider_snapshot("cursor", merged)
        merged["trend"] = trend
        auto_used = None
        if isinstance(merged.get("provider_windows"), dict):
            auto_block = merged["provider_windows"].get("auto")
            if isinstance(auto_block, dict):
                auto_used = auto_block.get("used_pct")
        if auto_used is None:
            auto_used = merged.get("primary_used_pct")
        if isinstance(auto_used, (int, float)):
            merged["headroom_pct"] = max(0.0, 100.0 - float(auto_used))
            merged["deficit"] = bool(trend.get("deficit"))
    return merged


def _cursor_probe_is_cacheable(data: dict[str, Any] | None) -> bool:
    """Any completed Cursor probe (including NEED_LOGIN) is worth caching."""
    if not isinstance(data, dict):
        return False
    if data.get("fetched_at"):
        return True
    return data.get("probe_state") in {"NEED_LOGIN", "NEED_PROBE", "healthy"}


def _reset_cursor_usage_state_for_tests() -> None:
    """Clear Cursor test state in its owning module, including the HTTP cache."""
    global _cursor_last_good
    _cursor_last_good = None
    cache_invalidate(CURSOR_CACHE_KEY)


def _record_cursor_probe_result(data: dict[str, Any] | None) -> bool:
    global _cursor_last_good
    if not _cursor_probe_is_cacheable(data):
        return False
    assert data is not None
    snapshot = dict(data)
    cache_set(CURSOR_CACHE_KEY, snapshot)
    _cursor_last_good = (time.monotonic(), snapshot)
    return True


def _with_cursor_observation_metadata(
    data: dict[str, Any],
    *,
    freshness: str,
    age_s: float | None,
) -> dict[str, Any]:
    result = dict(data)
    result.update(
        {
            "freshness": freshness,
            "stale": freshness == "stale_last_good",
            "age_s": age_s,
        }
    )
    return result


def _refresh_cursor_usage_live() -> dict[str, Any] | None:
    data = _fetch_cursor_lane_usage_live()
    if _record_cursor_probe_result(data):
        return _with_cursor_observation_metadata(data, freshness="fresh", age_s=0.0)
    return None


def trigger_cursor_background_refresh() -> None:
    """Start one bounded Cursor native refresh without making an API request wait."""
    global _cursor_refresh_thread
    with _cursor_refresh_lock:
        if _cursor_refresh_thread is not None and _cursor_refresh_thread.is_alive():
            return
        _cursor_refresh_thread = threading.Thread(
            target=_refresh_cursor_usage_live,
            name="cursor-usage-refresh",
            daemon=True,
        )
        _cursor_refresh_thread.start()


def get_cursor_lane_usage() -> dict[str, Any]:
    """Cursor lane: cache-only HTTP path; native probe runs in background."""
    cached = cache_get_with_age(CURSOR_CACHE_KEY, ttl=_cursor_cache_ttl_s())
    if cached is not None:
        val, age = cached
        stale_need_login = (
            isinstance(val, dict) and val.get("probe_state") == "NEED_LOGIN" and age >= _cursor_need_login_cache_ttl_s()
        )
        if _cursor_probe_is_cacheable(val) and not stale_need_login:
            return _with_cursor_observation_metadata(
                val,
                freshness="fresh",
                age_s=age,
            )

    if not _scheduler_is_running() and _on_demand_refresh_enabled():
        trigger_cursor_background_refresh()

    if _cursor_last_good is not None:
        t_mono, val = _cursor_last_good
        return _with_cursor_observation_metadata(
            val,
            freshness="stale_last_good",
            age_s=time.monotonic() - t_mono,
        )

    return _with_cursor_observation_metadata(
        {
            "lane": "cursor",
            "login_state": "unknown",
            "probe_state": "NEED_PROBE",
            "status": "unknown",
            "provider_windows": {
                "auto": {
                    "window": "monthly",
                    "label": "Cursor Models (Auto)",
                    "used_pct": None,
                    "remaining_pct": None,
                    "resets_at": None,
                },
                "api": {
                    "window": "monthly",
                    "label": "Other Models (API)",
                    "used_pct": None,
                    "remaining_pct": None,
                    "resets_at": None,
                },
                "grok_bot": {
                    "window": "weekly",
                    "label": "Grok Bot",
                    "used_pct": None,
                    "remaining_pct": None,
                    "resets_at": None,
                },
            },
            "fetched_at": None,
            "source": "cursor_native",
        },
        freshness="unavailable",
        age_s=None,
    )


def scheduler_status() -> dict[str, Any]:
    """Process-local snapshot for /api/health. Never calls the CLI."""
    now = time.monotonic()
    started = _last_refresh_started_at
    finished = _last_refresh_finished_at
    return {
        "scheduler_running": _scheduler_is_running(),
        "refresh_in_flight": _refresh_in_flight.locked(),
        "cache_ttl_s": _codexbar_cache_ttl_s(),
        "refresh_interval_s": _codexbar_refresh_interval_s(),
        "last_refresh_age_s": None if finished is None else round(now - finished, 3),
        "last_refresh_started_age_s": None if started is None else round(now - started, 3),
        "providers": list(SUBSCRIPTION_PROVIDERS),
    }


def codex_account_usage_snapshot(*, kick_refresh: bool = True) -> dict[str, dict[str, Any]]:
    """One cached row per Codex subscription account, keyed ``codex:a`` / ``codex:b`` (#12692).

    Each row carries its ``codex_account`` label and that account's numbers or
    its own unavailable reason. Cache-only, like :func:`get_provider_usage_data`.
    """
    return {
        key: get_provider_usage_data(key, kick_refresh=kick_refresh) for key in CODEX_ACCOUNT_USAGE_KEYS.values()
    }


def get_provider_usage_data(provider: str, *, kick_refresh: bool = True) -> dict[str, Any]:
    """Retrieve provider data from cache.

    HTTP and routing-budget always take this path. The CLI itself is owned by
    the periodic scheduler (API process) or by an explicit
    ``refresh_provider_usage_data`` caller. A cache miss here must not wait.

    When no scheduler is running (CLI in-process callers, tests), a cache miss
    still kicks a one-shot background refresh so the next read can see data.
    ``kick_refresh=False`` reads cache and last-known-good only.
    """
    if provider == "claude":
        return _probe_claude_native(timeout_s=0.0)
    if provider in {"claude:a", "claude:b"}:
        # Display-only account rows retain labelled stale readings. The generic
        # routing lane above still withholds expired capacity.
        return _probe_claude_native(timeout_s=0.0, account=provider.rsplit(":", 1)[1], include_stale=True)
    cache_key = f"codexbar_usage:{provider}"
    cached = cache_get_with_age(cache_key, ttl=_codexbar_cache_ttl_s())

    if cached is not None:
        val, age = cached
        if _is_usable_capacity(val):
            return _with_observation_metadata(
                val,
                freshness="fresh",
                age_s=age,
                provider=provider,
            )

    # Cache miss or expired. The scheduler owns refresh when the API is up.
    # Under pytest, skip the on-demand CLI fan-out so later tests do not
    # inherit a 25s in-flight lock; tests that need the kick opt in via
    # CODEXBAR_ON_DEMAND_REFRESH=1 or call trigger_background_refresh().
    if kick_refresh and not _scheduler_is_running() and _on_demand_refresh_enabled():
        trigger_background_refresh()

    # Serve last good data as stale fallback
    if provider in _last_good_data:
        t_mono, val = _last_good_data[provider]
        return _with_observation_metadata(
            val,
            freshness="stale_last_good",
            age_s=time.monotonic() - t_mono,
            provider=provider,
        )

    # Completely unavailable fallback
    lane = PROVIDER_TO_LANE.get(provider, provider)
    empty_win = {
        "used_pct": None,
        "remaining_pct": None,
        "resets_at": None,
        "window_minutes": None,
        "reset_description": None,
    }
    result = {
        "lane": lane,
        "primary_used_pct": None,
        "primary_remaining_pct": None,
        "secondary_used_pct": None,
        "secondary_remaining_pct": None,
        "tertiary_used_pct": None,
        "tertiary_remaining_pct": None,
        "weekly_used_pct": None,
        "weekly_remaining_pct": None,
        "windows": {"primary": dict(empty_win), "secondary": dict(empty_win), "tertiary": dict(empty_win)},
        "monthly_cap_usd": None,
        "monthly_used_usd": None,
        "weekly_resets_at": None,
        "weekly_pace_delta_pct": None,
        "weekly_expected_pct": None,
        "will_last_to_reset": None,
        "pace_summary": None,
        "source": "native_probe",
        "fetched_at": None,
        "freshness": "unavailable",
        "stale": False,
        "age_s": None,
        "status": "unavailable",
        "auth_error": "Subscription usage data unavailable",
        "error_kind": "unavailable",
        "error_code": None,
    }
    if provider in _CODEX_LABEL_BY_USAGE_KEY:
        result["codex_account"] = _CODEX_LABEL_BY_USAGE_KEY[provider]
    if provider == "gemini:b":
        result["agy_account"] = "b"
    failure = _last_failure_data.get(provider)
    if failure:
        result.update(
            {
                "auth_error": failure["failure_message"],
                "error_kind": failure["failure_kind"],
                "error_code": failure["failure_code"],
                "failure_kind": failure["failure_kind"],
                "last_failure_at": failure["last_failure_at"],
                "last_failure_code": failure["failure_code"],
            }
        )
    else:
        result.update({"failure_kind": "unavailable", "last_failure_at": None, "last_failure_code": None})
    return result
