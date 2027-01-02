"""Runtime observability API router.

Environment variables:
- ``LU_MONITOR_ALLOWED_HOSTS``: optional comma-separated HTTP ``Host`` authorities
  (``host`` or ``host:port``) accepted in addition to the loopback aliases of the
  bound port (``localhost``, ``127.0.0.1``, ``[::1]``) for every HTTP request.
  Unset or empty admits only the bound
  port's loopback aliases; any malformed entry fails closed with
  ``invalid_allowed_hosts_config``.
- ``LU_MONITOR_PRIVATE_GATE_KEY_FILE`` and ``LU_MONITOR_PRIVATE_GATE_HOST``:
  optional owner-only 64-char hex secret file and private host name enabling
  ``GET``/``HEAD`` to ``PRIVATE_GATE_READ_PATHS`` via a local reverse proxy; off by default.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import hashlib
import hmac
import importlib.util
import inspect
import ipaddress
import json
import math
import os
import re
import sqlite3
import stat
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.agent_identity import RETIRED_AGENT_ALIASES
from lu_machinery.agent_runtime import registry as agent_registry
from lu_machinery.agent_runtime.accounting import recorded_model_accounting_fields
from lu_machinery.agent_runtime.adapters.acpx import ACPX_SUPPORTED_PARTICIPANTS
from lu_machinery.agent_runtime.agy_accounts import AGY_LOGIN_CODES, agy_accounts_configured
from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_ACCOUNT_REFUSAL_CODES
from lu_machinery.agent_runtime.codex_accounts import (
    DEFAULT_CODEX_ACCOUNT,
    CodexAccountRefused,
    resolve_codex_account_label,
)
from lu_machinery.agent_runtime.failure_codes import RUNTIME_FAILURE_CODES
from lu_machinery.agent_runtime.usage import _iter_usage_records as _iter_usage_file_records
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.task_store_paths import collector_task_batch, read_monitor_task
from lu_machinery.config_layer import PACKAGED_SOURCE, config_cache_key, load_config_data
from lu_machinery.config_layer.agent_defaults import AGENT_DEFAULTS_CONFIG, load_agent_defaults_resolution
from lu_machinery.control_plane.storage import Authority, ControlPlaneError, StoreId, resolve_authority
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.fleet_comms import message_plane
from lu_machinery.fleet_comms.artifacts import RETENTION_EXPIRED_PREFIX
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError
from lu_machinery.lib.readonly_sqlite import SQLiteConnection, import_named_module, open_readonly
from lu_machinery.orchestration import codex_transport_health, dispatch_admission
from lu_machinery.orchestration.dead_worker_state import worker_liveness
from lu_machinery.review.model_catalog import VALID_CODEX_EFFORTS, canonical_model_id, load_model_catalog
from lu_machinery.secret_redactor import REDACTION, redact_text, redact_value
from lu_machinery.telemetry import emit

from . import account_logins, panel_values, subscriptions
from . import delegate_router as delegate_api
from .config import MonitorProjects, monitor_projects
from .model_stats_rows import current_catalog_model_ids
from .monitor_context import MonitorContext, get_ctx, resolve_context
from .monitor_context import production_context as production_context  # re-export: test monkeypatches
from .occupancy_sanitize import opaque_host_id
from .opsec_sanitize import sanitize_document, sanitize_text
from .panel_values import isoformat_z as _isoformat_z
from .state_helpers import cache_get_stored, cache_read_swr, ctx_cache_scope, swr_route

router = APIRouter(tags=["runtime"])


_KNOWN_OUTCOMES = ("ok", "error", "timeout", "rate_limited")
_RUNTIME_ATTRIBUTION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,99}$")
_RUNTIME_ATTRIBUTION_SOURCES = frozenset({"explicit", "session_env", "unknown"})
_RUNTIME_FAILURE_CODES = RUNTIME_FAILURE_CODES
_ACP_LEGACY_PARTICIPANTS = ("codex", "grok")
_ACP_MIN_PARTICIPANTS = 2
_ACP_MAX_PARTICIPANTS = 4
_ACP_ENABLED_PARTICIPANTS = frozenset(ACPX_SUPPORTED_PARTICIPANTS)
_ACP_STATES = frozenset({
    "CREATED",
    "INITIAL_FANOUT",
    "INITIAL_COMPLETE",
    "PARTIAL",
    "CROSS_EXCHANGE",
    "CROSS_EXCHANGE_COMPLETE",
    "SYNTHESIS",
    "COMPLETE",
    "PARTIAL_COMPLETE",
    "FAILED",
    "CANCELLED",
})
_ACP_EVENT_TYPES = frozenset({
    "CONVERSATION_CREATED",
    "CREATED",
    "STATE",
    "CALL_RESERVED",
    "CALL_TERMINAL",
    "SYNTHESIS_TERMINAL",
    "ORPHAN_RESERVATION",
    "INITIAL_FANOUT",
    "PARTICIPANT_MESSAGE",
    "PARTICIPANT_COMPLETE",
    "CROSS_EXCHANGE",
    "CROSS_EXCHANGE_MESSAGE",
    "CROSS_EXCHANGE_COMPLETE",
    "SYNTHESIS",
    "SYNTHESIS_COMPLETE",
    "DUPLICATE_SUPPRESSED",
    "BUDGET_EXHAUSTED",
    "DEADLINE_EXCEEDED",
    "FAILED",
    "CANCELLED",
})
_ACP_OUTCOMES = frozenset({
    "queued",
    "running",
    "succeeded",
    "partial",
    "failed",
    "cancelled",
    "duplicate_suppressed",
    "budget_exhausted",
    "deadline_exceeded",
})
_ACP_MESSAGE_EVENTS = frozenset({
    "PARTICIPANT_MESSAGE",
    "PARTICIPANT_COMPLETE",
    "CROSS_EXCHANGE_MESSAGE",
    "CROSS_EXCHANGE_COMPLETE",
    "CALL_TERMINAL",
    "SYNTHESIS_TERMINAL",
})
_ACP_TRANSCRIPT_KINDS = frozenset({"request", "reply", "synthesis"})
_ACP_TRANSCRIPT_AUTHORITY_PRODUCERS = frozenset({"authority-message"})
_ACP_TRANSCRIPT_MAX_MESSAGES = 32
_ACP_TRANSCRIPT_MAX_BODY_BYTES = 256 * 1024
_ACP_TRANSCRIPT_MAX_RESPONSE_BYTES = 512 * 1024
_ACP_TRANSCRIPT_SQLITE_TIMEOUT_S = 0.5
_ACP_TRANSCRIPT_MAX_CONCURRENCY = 4
_ACP_TRANSCRIPT_JSON_REDACT_MAX_DEPTH = 4
_ACP_TRANSCRIPT_JSON_REDACT_MAX_CONTAINER_DEPTH = 64
# JSON whitespace (RFC 8259 section 2), not str.strip()'s Unicode whitespace.
_ACP_JSON_WHITESPACE = " \t\n\r"
_ACP_TRANSCRIPT_CONCURRENCY_LOCK = Lock()
_ACP_TRANSCRIPT_ACTIVE_READS = 0
_ACP_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ACP_TRANSCRIPT_STATE_OK = "ok"
_ACP_TRANSCRIPT_STATE_BODY_EXPIRED = "body_expired"
_ACP_TRANSCRIPT_STATE_WITHHELD = "withheld"
_ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT = "missing_or_corrupt"
_ACP_TRANSCRIPT_STATE_BACKEND_UNAVAILABLE = "backend_unavailable"
_ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL = "oversized_or_partial"
_ACP_TRANSCRIPT_STATE_LABELS: dict[str, str] = {
    _ACP_TRANSCRIPT_STATE_OK: "ok",
    _ACP_TRANSCRIPT_STATE_BODY_EXPIRED: "body expired",
    _ACP_TRANSCRIPT_STATE_WITHHELD: "withheld",
    _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT: "missing or corrupt",
    _ACP_TRANSCRIPT_STATE_BACKEND_UNAVAILABLE: "backend unavailable",
    _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL: "oversized or partial",
}
_ACP_EVENT_TYPE_ALIASES = {
    "created": "CONVERSATION_CREATED",
    "conversation_created": "CONVERSATION_CREATED",
    "state": "STATE",
    "call_reserved": "CALL_RESERVED",
    "call_terminal": "CALL_TERMINAL",
    "synthesis_terminal": "SYNTHESIS_TERMINAL",
    "orphan_reservation": "ORPHAN_RESERVATION",
    "initial_fanout": "INITIAL_FANOUT",
    "fanout": "INITIAL_FANOUT",
    "participant_message": "PARTICIPANT_MESSAGE",
    "message": "PARTICIPANT_MESSAGE",
    "participant_complete": "PARTICIPANT_COMPLETE",
    "cross_exchange": "CROSS_EXCHANGE",
    "cross_exchange_message": "CROSS_EXCHANGE_MESSAGE",
    "cross_exchange_complete": "CROSS_EXCHANGE_COMPLETE",
    "synthesis": "SYNTHESIS",
    "synthesis_complete": "SYNTHESIS_COMPLETE",
    "duplicate_suppressed": "DUPLICATE_SUPPRESSED",
    "budget_exhausted": "BUDGET_EXHAUSTED",
    "deadline_exceeded": "DEADLINE_EXCEEDED",
    "budget_terminal": "BUDGET_EXHAUSTED",
    "deadline_terminal": "DEADLINE_EXCEEDED",
    "failed": "FAILED",
    "cancelled": "CANCELLED",
}


def _registry_path() -> Path | None:
    """Resolve the on-disk source of the live agent registry, fresh each call.

    Deliberately not a module-level constant: routing this through the
    imported ``lu_machinery.agent_runtime.registry`` module's own ``__file__`` keeps the
    on-disk source a single live indirection a test can repoint directly
    (``monkeypatch.setattr(agent_registry, "__file__", ...)``), instead of a
    second cached ``Path`` this router would need its own OPSEC fixture seam
    for.
    """
    source = getattr(agent_registry, "__file__", None)
    return Path(source).resolve() if source else None


def _registry_source_signature() -> tuple[int, int] | None:
    """Return a cheap change token for the runtime agent registry source."""
    registry_path = _registry_path()
    if registry_path is None:
        return None
    try:
        stat = registry_path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _registry_default_models(registry: Any) -> dict[str, str | None]:
    """Snapshot the registry defaults used by runtime observability."""
    entries = getattr(registry, "AGENTS", None)
    if not isinstance(entries, dict):
        raise ValueError("agent registry must define AGENTS as a dictionary")

    defaults: dict[str, str | None] = {}
    for name, entry in entries.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise ValueError("agent registry entries must be string-keyed dictionaries")
        model = entry.get("default_model")
        if model is not None and not isinstance(model, str):
            raise ValueError("agent registry default_model values must be strings or null")
        defaults[name] = model
    return defaults


def _load_registry_default_models() -> dict[str, str | None]:
    """Execute the registry source in isolation and return a validated snapshot."""
    registry_path = _registry_path()
    if registry_path is None:
        raise RuntimeError("agent registry source path is unavailable")
    spec = importlib.util.spec_from_file_location("_lu_runtime_registry_snapshot", registry_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load agent registry from {registry_path}")
    registry_snapshot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(registry_snapshot)
    return _registry_default_models(registry_snapshot)


_registry_refresh_lock = Lock()
_registry_signature = _registry_source_signature()
_registry_models = _registry_default_models(agent_registry)


def _refresh_agent_registry_if_changed() -> None:
    """Refresh registry-backed defaults after an on-disk registry update.

    The live ``lu_machinery.agent_runtime.registry`` module is never reloaded in place: a
    bad or incomplete write cannot corrupt concurrent runtime consumers. Its
    last known-good snapshot stays live and the next request retries the load.
    """
    global _registry_models, _registry_signature

    signature = _registry_source_signature()
    if signature is None or signature == _registry_signature:
        return

    with _registry_refresh_lock:
        signature = _registry_source_signature()
        if signature is None or signature == _registry_signature:
            return
        try:
            defaults = _load_registry_default_models()
        except Exception:
            return
        _registry_models = defaults
        _registry_signature = signature


def _parse_iso_datetime(value: str | None) -> datetime | None:
    try:
        return panel_values.parse_iso_datetime(value)
    except (ValueError, OverflowError):
        return None


def _usage_day_from_name(path: Path) -> date | None:
    stem = path.stem
    if not stem.startswith("usage_"):
        return None
    try:
        day_str = stem.rsplit("_", 1)[1]
        return date.fromisoformat(day_str)
    except (IndexError, ValueError):
        return None


def _usage_dir(ctx: MonitorContext | None = None) -> Path:
    return resolve_context(ctx).roots.batch_state_dir / "api_usage"


def _usage_files(
    *, days: int, usage_dir: Path | None = None, ctx: MonitorContext | None = None
) -> list[Path]:
    root = usage_dir if usage_dir is not None else _usage_dir(ctx)
    if not root.exists():
        return []
    today = datetime.now(UTC).date()
    earliest = today - timedelta(days=max(1, days) - 1)
    files: list[Path] = []
    # Hyphens are valid in both agent and entrypoint names, so the filename's
    # ``<agent>-<entrypoint>`` segment is intentionally not parsed here.
    # Callers apply exact filters to the JSONL record fields instead.
    for path in sorted(root.glob("usage_*.jsonl")):
        day = _usage_day_from_name(path)
        if day is None or day < earliest or day > today:
            continue
        files.append(path)
    return files


def _today_usage_files(ctx: MonitorContext | None = None) -> list[Path]:
    return _usage_files(days=1, ctx=ctx)


def _unreadable_summary(unreadable: dict[str, int]) -> dict[str, int]:
    """The #9868 unreadable-evidence shape: ``files``/``lines``/``records`` plus their total."""
    return {**unreadable, "total": sum(unreadable.values())}


class UsageRecords(list[dict[str, Any]]):
    """Usage JSONL records plus the strict reader's fault counts for that read (#9924).

    ``unreadable`` carries the #9868 summary shape so every caller can surface
    the counts in its response, including callers whose
    ``_iter_usage_records(paths)`` call shape stays frozen at one argument.
    """

    unreadable: dict[str, int]

    def __init__(self, records: list[dict[str, Any]], unreadable: dict[str, int]) -> None:
        super().__init__(records)
        self.unreadable = _unreadable_summary(unreadable)


def _iter_usage_records(paths: list[Path], unreadable: dict[str, int] | None = None) -> UsageRecords:
    """Parse usage JSONL records through the shared strict line reader.

    Every usage-file reader shares ``lu_machinery.agent_runtime.usage._iter_usage_records``
    (#9924): a line that is not strict UTF-8, not JSON, or not a JSON object is
    skipped and counted on ``unreadable`` — the ``{"files", "lines", "records"}``
    counter the usage summaries expose — never raised, never silently dropped.
    Valid rows from the same file and from later files still count. The returned
    list always carries the read's counts on its ``unreadable`` attribute in the
    #9868 summary shape, even when the caller passes no counter, so production
    callers surface them in API responses instead of discarding them.
    """
    sink: dict[str, int] = unreadable if unreadable is not None else {"files": 0, "lines": 0, "records": 0}
    records: list[dict[str, Any]] = []
    for path in paths:
        records.extend(_iter_usage_file_records(path, sink))
    return UsageRecords(records, sink)


def _new_outcome_bucket() -> dict[str, Any]:
    bucket: dict[str, Any] = {"total": 0, "total_duration_s": 0.0}
    for key in _KNOWN_OUTCOMES:
        bucket[key] = 0
    return bucket


def _update_outcome_bucket(bucket: dict[str, Any], record: dict[str, Any]) -> None:
    bucket["total"] += 1
    outcome = str(record.get("outcome") or "")
    if outcome in _KNOWN_OUTCOMES:
        bucket[outcome] += 1
    duration = record.get("duration_s")
    if isinstance(duration, (int, float)):
        bucket["total_duration_s"] = round(bucket["total_duration_s"] + float(duration), 3)


_LAST_USED_MODELS_CACHE_MAX = 16
_LAST_USED_MODELS_CACHE: OrderedDict[
    tuple[str, int, str],
    tuple[tuple[tuple[str, int, int, int, int], ...], dict[str, tuple[datetime, str]], dict[str, int]],
] = OrderedDict()
_LAST_USED_MODELS_CACHE_LOCK = Lock()
_ADAPTER_ROSTER_CACHE_MAX = 8
_ADAPTER_ROSTER_CACHE: OrderedDict[
    str,
    tuple[tuple[Any, ...], tuple[tuple[str, str, Any, tuple[str, ...]], ...]],
] = OrderedDict()
_ADAPTER_ROSTER_CACHE_LOCK = Lock()
_ORIG_USAGE_FILES = _usage_files
_ORIG_ITER_USAGE_RECORDS = _iter_usage_records
_ORIG_IMPORT_NAMED_MODULE = import_named_module


def _last_used_agent_models(
    *, days: int = 7, ctx: MonitorContext | None = None, unreadable: dict[str, int] | None = None
) -> dict[str, str]:
    """The model each agent used last, from its newest dispatched task or runtime usage record.

    Dispatched tasks write no usage record, so their own records name the model.
    ``unreadable`` receives the strict reader's fault counts (#9924) the same
    way ``lu_machinery.agent_runtime.usage.has_headroom`` exposes them; omitted means the
    counts are computed but not surfaced to the caller.
    """
    files = _usage_files(days=days, ctx=ctx)
    use_cache = _usage_files is _ORIG_USAGE_FILES and _iter_usage_records is _ORIG_ITER_USAGE_RECORDS
    cache_key: tuple[str, int, str] | None = None
    file_stamps: tuple[tuple[str, int, int, int, int], ...] | None = None
    if use_cache:
        stamps: list[tuple[str, int, int, int, int]] = []
        try:
            for path in files:
                st = path.stat()
                stamps.append((path.name, st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino))
        except OSError:
            use_cache = False
        else:
            file_stamps = tuple(stamps)
            cache_key = (os.fspath(_usage_dir(ctx)), int(days), datetime.now(UTC).date().isoformat())
            with _LAST_USED_MODELS_CACHE_LOCK:
                cached = _LAST_USED_MODELS_CACHE.get(cache_key)
                if cached is not None and cached[0] == file_stamps:
                    _LAST_USED_MODELS_CACHE.move_to_end(cache_key)
                    if unreadable is not None:
                        for k, v in cached[2].items():
                            unreadable[k] = unreadable.get(k, 0) + v
                else:
                    cached = None
            if cached is not None:  # the task records are read outside the lock
                return _newest_models(cached[1], _dispatched_models(days, ctx))

    local_unreadable = {"files": 0, "lines": 0, "records": 0}
    latest_by_agent: dict[str, tuple[datetime, str]] = {}
    for record in _iter_usage_records(files, local_unreadable):
        agent = record.get("agent")
        model = record.get("model")
        if not isinstance(agent, str) or not isinstance(model, str):
            continue
        model_str = model.strip()
        if not model_str:
            continue
        ts = _parse_iso_datetime(record.get("ts")) or datetime.min.replace(tzinfo=UTC)
        current = latest_by_agent.get(agent)
        if current is None or ts >= current[0]:
            latest_by_agent[agent] = (ts, model_str)
    if unreadable is not None:
        for k, v in local_unreadable.items():
            unreadable[k] = unreadable.get(k, 0) + v
    if use_cache and cache_key is not None and file_stamps is not None:
        with _LAST_USED_MODELS_CACHE_LOCK:
            _LAST_USED_MODELS_CACHE[cache_key] = (file_stamps, latest_by_agent, dict(local_unreadable))
            _LAST_USED_MODELS_CACHE.move_to_end(cache_key)
            while len(_LAST_USED_MODELS_CACHE) > _LAST_USED_MODELS_CACHE_MAX:
                _LAST_USED_MODELS_CACHE.popitem(last=False)
    return _newest_models(latest_by_agent, _dispatched_models(days, ctx))


def _dispatched_models(days: int, ctx: MonitorContext | None) -> dict[str, tuple[datetime, str | None]]:
    """When and with which model each agent's newest dispatched task started; a model that nobody knows is None."""
    latest: dict[str, tuple[datetime, str | None]] = {}
    since = datetime.now(UTC) - timedelta(days=days)
    records, _complete = delegate_api.records_since(delegate_api._tasks_dir(ctx), since.timestamp())
    for _path, record, _changed in records or ():
        agent, started = record.get("agent"), _parse_iso_datetime(record.get("started_at"))
        # An old record changes again when it is settled or archived, so its own start counts.
        if not isinstance(agent, str) or started is None or started < since or record.get("never_started_reason") is not None:
            continue
        if agent not in latest or started > latest[agent][0]:
            names = (record.get(name) for name in ("observed_model", "resolved_model", "model"))
            # The dispatcher writes "unknown" where the provider named no model; the one asked for is then the best answer.
            latest[agent] = (started, panel_values.model(next((name for name in names if name and name != "unknown"), None)))
    return latest


def _newest_models(*readings: Mapping[str, tuple[datetime, str | None]]) -> dict[str, str]:
    newest: dict[str, tuple[datetime, str | None]] = {}
    for reading in readings:
        for agent, used in reading.items():
            newest[agent] = max(newest.get(agent, used), used, key=lambda reading: reading[0])
    return {agent: model for agent, (_, model) in newest.items() if model is not None}


def _closed_agent(defaults: object) -> bool:
    """Whether the job table or the catalog closes every model that this agent may run."""
    allowed = defaults.get("allowed_models") if isinstance(defaults, dict) else None
    if not isinstance(allowed, list) or not allowed:
        return False
    models = load_model_catalog()["models"]
    closed = {model for model in allowed if models.get(model, {}).get("modes") == []}
    return set(allowed) <= closed | set(load_config_data("job_routing.yaml")["never"])


def _adapters_dir(ctx: MonitorContext) -> Path:
    """Resolve the installed adapters package from the explicit context root.

    A fixture context (``ctx.root is not None``) must never enumerate — and so
    never echo — the real installed adapter modules into a scanned response; it
    gets a definitely empty directory under its own disposable root instead.
    """
    if ctx.root is not None:
        return ctx.root / "runtime_adapters_fixture_stub"
    return machinery_path("agent_runtime/adapters")


def _agent_defaults_stat_key() -> tuple[Any, ...] | None:
    try:
        return config_cache_key(AGENT_DEFAULTS_CONFIG)
    except Exception:
        return None


def _discover_adapter_specs(adapters_dir: Path) -> tuple[tuple[str, str, Any, tuple[str, ...]], ...]:
    """Inspect adapter modules once per directory and ``agent_defaults.yaml`` file-stamp signature."""
    py_files = sorted(adapters_dir.glob("*.py")) if adapters_dir.is_dir() else []
    stamps: list[tuple[str, int, int]] = []
    for path in py_files:
        if path.stem in {"__init__", "acpx", "base"} or path.stem.startswith("_"):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        stamps.append((path.name, st.st_mtime_ns, st.st_size))
    dir_key = os.fspath(adapters_dir)
    defaults_stamp = _agent_defaults_stat_key()
    stamp_key: tuple[Any, ...] = (tuple(stamps), defaults_stamp)
    use_cache = import_named_module is _ORIG_IMPORT_NAMED_MODULE and defaults_stamp is not None
    if use_cache:
        with _ADAPTER_ROSTER_CACHE_LOCK:
            cached = _ADAPTER_ROSTER_CACHE.get(dir_key)
            if cached is not None and cached[0] == stamp_key:
                _ADAPTER_ROSTER_CACHE.move_to_end(dir_key)
                return cached[1]

    specs: list[tuple[str, str, Any, tuple[str, ...]]] = []
    import_failed = False
    for path in py_files:
        # Skip non-agent helper modules.
        if path.stem in {"__init__", "acpx", "base"} or path.stem.startswith("_"):
            continue
        try:
            module = import_named_module(f"lu_machinery.agent_runtime.adapters.{path.stem}")
        except Exception:
            import_failed = True
            continue

        for _, obj in inspect.getmembers(module, inspect.isclass):
            if obj.__module__ != module.__name__:
                continue
            if not hasattr(obj, "name") or not all(hasattr(obj, attr) for attr in ("default_model", "supported_modes")):
                continue
            build_invocation = getattr(obj, "build_invocation", None)
            if not callable(build_invocation):
                continue
            if not callable(getattr(obj, "parse_response", None)):
                continue
            try:
                source = inspect.getsource(build_invocation)
            except (OSError, TypeError):
                source = ""
            if 'shutil.which("claude")' in source:
                binary = "claude"
            elif "@anthropic-ai/claude-code@latest" in source:
                binary = "npx @anthropic-ai/claude-code@latest"
            elif 'shutil.which("gemini")' in source:
                binary = "gemini"
            elif 'shutil.which("codex")' in source:
                binary = "codex"
            else:
                binary = str(obj.name)

            agent_name = str(obj.name)
            # Retired CLI seats (gemini→agy, glm→cursor) stay off the live roster.
            # Usage history may still mention them; inventory must not.
            if agent_name in RETIRED_AGENT_ALIASES:
                break
            specs.append((
                agent_name,
                binary,
                getattr(obj, "default_model", None),
                tuple(sorted(str(mode) for mode in getattr(obj, "supported_modes", []))),
            ))
            break
    frozen = tuple(specs)
    if use_cache and not import_failed:
        with _ADAPTER_ROSTER_CACHE_LOCK:
            _ADAPTER_ROSTER_CACHE[dir_key] = (stamp_key, frozen)
            _ADAPTER_ROSTER_CACHE.move_to_end(dir_key)
            while len(_ADAPTER_ROSTER_CACHE) > _ADAPTER_ROSTER_CACHE_MAX:
                _ADAPTER_ROSTER_CACHE.popitem(last=False)
    return frozen


def list_runtime_agents(ctx: MonitorContext, unreadable: dict[str, int] | None = None) -> list[dict[str, Any]]:
    _refresh_agent_registry_if_changed()
    defaults_res = load_agent_defaults_resolution()
    defaults_agents = defaults_res.data.get("agents", {}) if isinstance(defaults_res.data, dict) else {}
    last_used = _last_used_agent_models(ctx=ctx, unreadable=unreadable)
    adapters_dir = _adapters_dir(ctx)
    agents: list[dict[str, Any]] = []
    for agent_name, binary, class_default, supported_modes in _discover_adapter_specs(adapters_dir):
        if _closed_agent(defaults_agents.get(agent_name)):
            continue
        override_source = defaults_res.sources.get(f"agents.{agent_name}.default_model", PACKAGED_SOURCE)
        if override_source != PACKAGED_SOURCE and isinstance(defaults_agents.get(agent_name), dict):
            registry_default = defaults_agents[agent_name].get("default_model")
        else:
            registry_default = _registry_models.get(agent_name, class_default)
        last_model = last_used.get(agent_name)
        headroom_model = last_model or registry_default
        agents.append({
            "name": agent_name,
            "binary": binary,
            "default_model": registry_default,
            "last_used_model": last_model,
            "headroom_model": headroom_model,
            "supported_modes": list(supported_modes),
        })
    return agents


def summarize_runtime_usage(
    *,
    days: int = 7,
    agent: str | None = None,
    entrypoint: str | None = None,
    usage_dir: Path | None = None,
    ctx: MonitorContext | None = None,
    unreadable: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Aggregate usage records over the window.

    ``unreadable`` reports the strict reader's fault counts in the #9868 shape:
    lines that were not strict UTF-8, not JSON, or not JSON objects never count
    toward ``records_total`` and are never silently dropped (#9924). A caller
    that passes its own counter (the orient collector aggregating several
    reads) receives this read's faults on that counter; the response field
    then reflects the shared counter, not this read alone.
    """
    window_days = min(max(1, int(days)), 30)
    by_agent: dict[str, dict[str, Any]] = defaultdict(_new_outcome_bucket)
    by_entrypoint: dict[str, dict[str, Any]] = defaultdict(_new_outcome_bucket)
    total = 0

    records = _iter_usage_records(_usage_files(days=window_days, usage_dir=usage_dir, ctx=ctx), unreadable)
    for record in records:
        record_agent = record.get("agent")
        record_entrypoint = record.get("entrypoint")
        if agent and record_agent != agent:
            continue
        if entrypoint and record_entrypoint != entrypoint:
            continue
        total += 1
        if record_agent:
            _update_outcome_bucket(by_agent[str(record_agent)], record)
        if record_entrypoint:
            _update_outcome_bucket(by_entrypoint[str(record_entrypoint)], record)

    return {
        "window_days": window_days,
        "records_total": total,
        "by_agent": dict(by_agent),
        "by_entrypoint": dict(by_entrypoint),
        "unreadable": records.unreadable,
    }


def recent_runtime_records(*, limit: int = 50, ctx: MonitorContext | None = None) -> dict[str, Any]:
    record_limit = min(max(1, int(limit)), 500)
    summaries: list[dict[str, Any]] = []
    records = _iter_usage_records(_today_usage_files(ctx))
    for record in records:
        ts = _parse_iso_datetime(record.get("ts"))
        initiator = record.get("initiator")
        if not isinstance(initiator, str) or not _RUNTIME_ATTRIBUTION_ID.fullmatch(initiator):
            initiator = "unknown"
        source_provenance = record.get("attribution_source")
        if not isinstance(source_provenance, str) or source_provenance not in _RUNTIME_ATTRIBUTION_SOURCES:
            source_provenance = "unknown"
        source_task_id = record.get("attribution_task_id")
        if not isinstance(source_task_id, str) or not _RUNTIME_ATTRIBUTION_ID.fullmatch(source_task_id):
            source_task_id = None
        failure_code = record.get("failure_code")
        if not isinstance(failure_code, str) or failure_code not in _RUNTIME_FAILURE_CODES:
            outcome = record.get("outcome")
            if isinstance(outcome, str) and outcome in {"timeout", "hard_timeout", "stalled"}:
                failure_code = "timeout"
            elif outcome == "rate_limited":
                failure_code = "rate_limited"
            else:
                failure_code = None if outcome is None or outcome == "ok" else "unknown"
        summaries.append({
            "ts": _isoformat_z(ts) if ts else record.get("ts"),
            "agent": record.get("agent"),
            "entrypoint": record.get("entrypoint"),
            "via": record.get("entrypoint"),
            "source": initiator,
            "source_provenance": source_provenance,
            "source_task_id": source_task_id,
            "model": record.get("model"),
            **recorded_model_accounting_fields(record),
            "outcome": record.get("outcome"),
            "failure_code": failure_code,
            "duration_s": record.get("duration_s"),
        })
    summaries.sort(key=lambda item: _parse_iso_datetime(item.get("ts")) or datetime.min.replace(tzinfo=UTC), reverse=True)
    return {"records": summaries[:record_limit], "unreadable": records.unreadable}


ACP_CONVERSATIONS_TTL_S = 15.0


# ---------------------------------------------------------------------
# Routing page (/api/runtime/routing)
# ---------------------------------------------------------------------
#
# Work is routed in four places: the brief names the worker's model, the dispatch
# picks the account, dispatch admission admits or defers a write, and the reviewer
# resolver seats each review. This view reads the evidence each dispatch already
# records on its task record (with the admission snapshot it took) and keeps no store.

# The scan is served stale-while-revalidate; the page's freshness bound allows two refreshes.
ROUTING_TTL_S = 30.0
ROUTING_STALE_AFTER_S = 90.0
ROUTING_WINDOW_S = 24 * 3600.0
# A start later than this past the snapshot time is a bad clock or a bad record, not a decision.
ROUTING_FUTURE_SKEW_S = 300.0
# A scan takes up to about 1 s on a full store: a read waits this long (routes answer within 1 s) and
# otherwise answers "pending"; the page reads again after 3 s.
ROUTING_WAIT_S = 0.5
# Admission meters in page order, with the subscription account each one bills.
ROUTING_POOLS: tuple[tuple[str, str], ...] = (
    ("claude:a", "Claude a"),
    ("claude:b", "Claude b"),
    ("codex:a", "Codex a"),
    ("codex:b", "Codex b"),
    ("agy:gemini", "AGY Gemini"),
    ("agy:claude_gpt", "AGY Claude/GPT"),
    ("grok+cursor", "Grok+Cursor"),
)
# AGY account b's own pools, listed only while the fleet has two AGY accounts (agy_accounts.py).
_AGY_B_ROUTING_POOLS = (("agy:gemini:b", "AGY b Gemini"), ("agy:claude_gpt:b", "AGY b Claude/GPT"))
_ROUTING_POOL_LABELS = dict((*ROUTING_POOLS, *_AGY_B_ROUTING_POOLS))


def routing_pools() -> tuple[tuple[str, str], ...]:
    if not agy_accounts_configured():
        return ROUTING_POOLS
    at = ROUTING_POOLS.index(("agy:claude_gpt", "AGY Claude/GPT")) + 1
    return (*ROUTING_POOLS[:at], *_AGY_B_ROUTING_POOLS, *ROUTING_POOLS[at:])


# Closed public vocabularies: a value outside them is published as None ("not recorded"), never verbatim.
_ROUTING_RISKS = frozenset({"low", "medium", "high", "critical"})
_ROUTING_PROFILES = frozenset({"code", "infra", "ukrainian"})
# Statuses dispatch records; any other value (a typo, trailing space, non-string) is an unreadable record.
_ROUTING_STATUSES = dispatch_admission.ACTIVE_STATUSES | dispatch_admission._KNOWN_TERMINAL_STATUSES | {
    "settling", "blocked", "dry-run", "dry_run",
}
_ROUTING_ROLES = frozenset({
    "implementation", "implementer", "review", "reviewer", "advisory", "advisor", "evaluation", "evaluator",
    "analyst", "quality", "test", "recon", "integrator", "verification", "investigation", "investigator", "design",
    "writer", "architect", "operations", "critic", "research", "researcher", "planner", "orchestrator", "author",
    "driver",
})
_ROUTING_ACTIVE = dispatch_admission.ACTIVE_STATUSES
# A recorded worker identity, as dispatch writes it: the boot id and the process start time in clock ticks.
_ROUTING_PROCESS_START = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9]+", re.ASCII)
# Every mode dispatch records; any other value leaves the kind of work, and so its admission, unknown.
_ROUTING_MODES = dispatch_admission.WRITE_CAPABLE_MODES | {"read-only"}
# Fixed public text for each typed start refusal; nothing a record carries as free text is shown.
_ROUTING_START_REFUSALS = {
    StartRefusal.CAPACITY.value: ("deferred", "admission deferred it"),
    StartRefusal.HEADROOM.value: ("refused", "refused: the pool had no allowance headroom"),
    StartRefusal.ACCOUNT.value: ("refused", "refused: the account check failed"),
    StartRefusal.ELIGIBILITY.value: ("refused", "refused: the route is not eligible"),
    StartRefusal.MODEL_UNAVAILABLE.value: ("refused", "refused: the model is unavailable"),
    StartRefusal.PLACEMENT.value: ("refused", "refused: no worker placement"),
    StartRefusal.BOUNDARY.value: ("refused", "refused by the write boundary"),
    StartRefusal.SETUP.value: ("refused", "refused during setup"),
    StartRefusal.REVIEW_SETUP.value: ("refused", "refused during review setup (round budget or target)"),
}
# A refusal marker that proves nothing: malformed, contradicting the record's lifecycle, or a code dispatch never writes.
_ROUTING_REFUSAL_UNKNOWN = "unknown"
# Codes only the dispatch CLI writes, before any launch (``dispatcher/cli.py`` ``record_refusal``): launch evidence
# contradicts them. Admission's own deferral (capacity) also records the denial it was.
_ROUTING_PRE_LAUNCH_CODES = frozenset({StartRefusal.CAPACITY.value, StartRefusal.ELIGIBILITY.value})
_ROUTING_METER_DEFERS = {
    "exhausted": "the pool's allowance is used up",
    "near_cap": "the pool's allowance is nearly used up",
    "rate_limited": "the pool was rate limited in the last few minutes",
    "cap": "the pool's write-worker cap was reached",
    "cadence": "another write had just started on this pool (launches are spaced out)",
}
# Admission's own names for the limits a start hit (``AdmissionDecision.limits_hit``).
_ROUTING_LIMITS = {
    "disk": "the disk is too full",
    "host_memory": "host memory is below the floor",
    "host_reading": "a host reading was missing",
    "load": "host CPU load is above the limit",
    "memory_pressure": "the host is short of memory (kernel pressure)",
    "orchestrator_turns": "the host's orchestrator cap was reached",
    "release_hold": "a release holds new starts",
    "release_pause": "a release pause is active",
    "subscription": "the pool's allowance check refused it",
    "test_slots": "too many runs are waiting for test slots",
    "worker_memory_pool": "the shared worker memory pool is full",
    "write_workers": "the host's write-worker cap was reached",
}
_ROUTING_CLAUDE_ACCOUNT_SOURCES = {
    "explicit": "helper",
    "config-override": "config_override",
    "default-file": "saved_default",
    "builtin": "builtin_default",
    "pace": "pace",
}


type _RoutingLabelReader = Callable[[object], str | None]


def _routing_label_reader(read: _RoutingLabelReader) -> _RoutingLabelReader:
    """Reuse short label resolutions within one scan, even for unknown labels."""
    cached = functools.lru_cache(maxsize=128)(read)

    def resolve(value: object) -> str | None:
        # Malformed records may contain unhashable or arbitrarily long values.
        return cached(value) if isinstance(value, str) and len(value) <= 100 else read(value)

    return resolve


class _RoutingMalformed(ValueError):
    """A task record in the window whose identity or start time cannot be read."""


def _routing_iso_z(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _routing_number(value: object) -> float | None:
    number = panel_values.number(value)  # NaN, infinities, bools and huge magnitudes are unmeasured
    return None if number is None else float(number)


def _routing_started(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _routing_meter(
    agent: object, model: object, claude_account: object, codex_account: object, agy_account: object = None,
) -> str | None:
    """Admission's meter for these fields, given only string inputs; anything else has no pool."""
    texts = [value if isinstance(value, str) else None
             for value in (agent, model, claude_account, codex_account, agy_account)]
    meter = dispatch_admission.subscription_meter(
        texts[0], model=texts[1], claude_account=texts[2], codex_account=texts[3], agy_account=texts[4],
    )
    return meter if meter in _ROUTING_POOL_LABELS else None


def _routing_failed_checks(record: Mapping[str, Any], *, write: bool = False) -> str:
    """The checks admission recorded as failed (``limits_hit``), in fixed words.

    The numbers in the record are rounded, so comparing them here could contradict the decision. Admission's
    free-text ``failures`` are never copied: a failure no typed field names is "another admission check".
    """
    failing: list[str] = []
    defer, meter = record.get("meter_defer"), record.get("meter")
    words = dict(_ROUTING_LIMITS)
    if isinstance(defer, str) and defer in _ROUTING_METER_DEFERS:
        pool = _ROUTING_POOL_LABELS.get(meter) if isinstance(meter, str) else None
        words["subscription"] = f"{pool + ': ' if pool else ''}{_ROUTING_METER_DEFERS[defer]}"
        failing.append(words["subscription"])
    if record.get("load_defer") == dispatch_admission.LoadDefer.UNAVAILABLE:
        words["host_reading"] = "host CPU load could not be read"
        failing.append(words["host_reading"])
    elif record.get("load_defer") == dispatch_admission.LoadDefer.ABOVE_LIMIT:
        failing.append(words["load"])
    hit = record.get("limits_hit")
    failing.extend(words.get(str(name), "another admission check") for name in (hit if isinstance(hit, list) else []))
    if record.get("admitted") is False and not failing:
        failing.append("another admission check")
    load = _routing_load_passed(record, write=write)
    return "; ".join(dict.fromkeys(failing)) + (f" ({load})" if failing and load else "")


def _routing_load_passed(record: Mapping[str, Any], *, write: bool = False) -> str | None:
    """What admission made of a CPU load that stopped nothing; None when it did, or this host's was not judged."""
    if record.get("load_defer") or not isinstance(record.get("proc_available"), bool):
        return None
    hit = record.get("limits_hit")
    if isinstance(hit, list):
        if "load" in hit:
            return None
        if _routing_number(record.get("load_per_cpu")) is None:
            return "host CPU load could not be read, which does not stop a writer" if write else None
        return "host CPU load was within the limit"
    if write and "load_per_cpu" in record and record["load_per_cpu"] is None:
        return "host CPU load could not be read, which does not stop a writer"
    return None


def _routing_codex_chooser(account: object) -> str | None:
    # Dispatch resolves an omitted account before recording it. The default
    # label cannot distinguish an explicit choice from no choice.
    try:
        label = resolve_codex_account_label(account)
    except CodexAccountRefused:
        return None
    return "not_recorded" if label == DEFAULT_CODEX_ACCOUNT else "helper"


def _routing_account_by(
    record: Mapping[str, Any], pool: str | None, codex_chooser: _RoutingLabelReader,
) -> str | None:
    """Who chose the account: the dispatch's explicit account (the account helper), the pace choice, a default,
    or the only account."""
    agent = record.get("agent")
    choice = record.get("account_choice")
    if agent in ("claude", "codex", "agy") and isinstance(choice, Mapping):
        # Dispatch records its account choice (lu_machinery.dispatcher.pool_pace) since the pace selector.
        source = choice.get("source")
        if source == "default":
            source = choice.get("default_source")
        return _ROUTING_CLAUDE_ACCOUNT_SOURCES.get(source) if isinstance(source, str) else None
    if agent == "claude":
        source = record.get("claude_account_source")
        return _ROUTING_CLAUDE_ACCOUNT_SOURCES.get(source) if isinstance(source, str) else None
    if agent == "codex":
        return codex_chooser(record.get("codex_account"))
    if agent == "agy" and record.get("agy_account") is not None:
        # A labelled AGY run without a choice record was pinned on the command line.
        return "helper"
    # One AGY account (no label recorded) and Grok+Cursor have one subscription: nothing chooses an account.
    return "single_account" if pool is not None else None


def _routing_same_model(left: str, right: str) -> bool:
    return (canonical_model_id(left) or left.casefold()) == (canonical_model_id(right) or right.casefold())


def _routing_substitution(
    record: Mapping[str, Any], model: str | None, read_model: _RoutingLabelReader,
) -> str | None:
    """Plain text when the record shows the run used another model than the one asked for."""
    substitution = record.get("substitution")
    if isinstance(substitution, Mapping) and substitution.get("substituted") is True:
        actual = read_model(substitution.get("actual_model"))
        requested = read_model(substitution.get("requested_model")) or model
        if actual and requested and not _routing_same_model(requested, actual):
            return f"asked for {requested}; the runtime ran {actual}"
    observed = read_model(recorded_model_accounting_fields(record).get("observed_model"))
    if observed and model and not _routing_same_model(model, observed):
        return f"asked for {model}; the provider reported {observed}"
    return None


def _routing_refusal(record: Mapping[str, Any]) -> tuple[str | None, bool]:
    """The start refusal a record proves, and whether the record is the CLI's refusal record.

    The code is None when the record has no marker, and ``_ROUTING_REFUSAL_UNKNOWN``
    when the marker proves nothing: admission's own classification
    (``classify_never_started_refusal``) finds it inconsistent with the record's
    lifecycle, dispatch never writes the code, a code only the CLI writes before
    launch is on any other record, or an admitting snapshot contradicts admission's
    deferral. The CLI's refusal record (``store.record_admission_refusal``) is a
    pre-launch record under a fresh id that names the id asked for
    (``requested_task_id``) and copies no account; any other refused record is the
    task's own, with its own id and account fields, launched or not.
    """
    code = record.get("never_started_reason")
    if code is None:
        return None, False
    if not isinstance(code, str):
        return _ROUTING_REFUSAL_UNKNOWN, False
    pre_launch, contradiction = dispatch_admission.classify_never_started_refusal(record)
    if contradiction is not None or code not in _ROUTING_START_REFUSALS:
        return _ROUTING_REFUSAL_UNKNOWN, False
    cli_record = pre_launch and "requested_task_id" in record
    snapshot = record.get("admission")
    admitted = isinstance(snapshot, Mapping) and snapshot.get("admitted") is True
    if code in _ROUTING_PRE_LAUNCH_CODES and (not cli_record or (code == StartRefusal.CAPACITY.value and admitted)):
        return _ROUTING_REFUSAL_UNKNOWN, False
    return code, cli_record


def _routing_admission(record: Mapping[str, Any], *, write: bool, refusal: str | None) -> dict[str, Any]:
    """The admission outcome a record proves, in fixed words; missing or contradictory evidence is unknown."""
    snapshot = record.get("admission")
    failing = _routing_failed_checks(snapshot, write=write) if isinstance(snapshot, Mapping) else ""
    if refusal == _ROUTING_REFUSAL_UNKNOWN:
        return {"state": "unknown", "reason": "its refusal marker contradicts the record"}
    if refusal is not None:
        state, reason = _ROUTING_START_REFUSALS[refusal]
        if failing and state == "deferred":
            reason = f"{reason}: {failing}"
        return {"state": state, "reason": reason}
    if not write and not isinstance(snapshot, Mapping):
        # Read-only work is pool-checked since #2107; an older record without a snapshot was never checked.
        return {"state": "not_checked", "reason": "read-only work is not admission-checked"}
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("admitted"), bool):
        return {"state": "unknown", "reason": "no admission record"}
    if snapshot["admitted"]:
        return {"state": "admitted", "reason": _routing_load_passed(snapshot, write=write)}
    if snapshot.get("forced") is True:
        return {"state": "forced", "reason": f"started by an admission override{': ' + failing if failing else ''}"}
    return {"state": "unknown", "reason": "started although its admission record did not admit it"}


def _routing_pool(record: Mapping[str, Any], model: str | None, refusal: str | None, cli_record: bool) -> str | None:
    if refusal == _ROUTING_REFUSAL_UNKNOWN:
        return None  # the record contradicts itself: which pool it meant is unknown
    snapshot = record.get("admission")
    recorded_meter = snapshot.get("meter") if isinstance(snapshot, Mapping) else None
    if isinstance(recorded_meter, str) and recorded_meter in _ROUTING_POOL_LABELS:
        return recorded_meter  # the meter admission judged
    if cli_record:
        # The CLI's refusal record copies no account, so without a recorded meter the pool is unknown.
        return None
    agent = record.get("agent")
    if not isinstance(agent, str):
        return None  # no agent, no meter; the row and its outcome stay readable
    # Admission splits these agents' meters by model or account (``gemini`` is AGY's older route name) and
    # defaults a missing one: here the pool is unknown instead.
    split = {"agy": model, "gemini": model, "claude": record.get("claude_account"), "codex": record.get("codex_account")}
    if agent in split and not isinstance(split[agent], str):
        return None
    return _routing_meter(
        agent, model, record.get("claude_account"), record.get("codex_account"), record.get("agy_account"))


def _routing_status(record: Mapping[str, Any], *, now: datetime) -> tuple[str, bool]:
    """The record's status word, and whether its worker is live; raises ``_RoutingMalformed`` when unknowable.

    A starting dispatch is live by admission's own slot rule: without a worker PID,
    when it is not orphaned and ``pidless_spawning_holds_slot`` holds (owner, grace
    and clock-skew bounds); with one, unless its worker is proven dead. A running one is live only on the
    worker-identity check (PID and start time); a dead one is a zombie, and one
    whose liveness cannot be proven, or whose recorded identity is not one
    dispatch writes, is unreadable.
    """
    status = record.get("status")
    if not isinstance(status, str) or status not in _ROUTING_STATUSES:
        raise _RoutingMalformed("status unreadable or unsupported")
    if status not in _ROUTING_ACTIVE:
        return status, False
    identity = record.get("schema_version") == 2  # the records whose liveness compares a recorded start time
    start = record.get("process_start")
    if identity and start is not None and not (isinstance(start, str) and _ROUTING_PROCESS_START.fullmatch(start)):
        raise _RoutingMalformed("worker identity unreadable")  # compared as recorded, it would prove a death
    if status == "spawning":
        if dispatch_admission._parse_pid(record.get("pid")) is None:  # admission's own reading of the pid
            state = dict(record)
            return status, not dispatch_admission.is_orphaned_pidless_record(state) and (
                dispatch_admission.pidless_spawning_holds_slot(
                    state, now=now, task_id=str(record.get("task_id")), pid_alive=dispatch_admission.process_alive,
                )
            )
        return status, worker_liveness(dict(record), pid_alive=dispatch_admission.process_alive) is not False
    if identity and start is None:
        raise _RoutingMalformed("worker identity not recorded")  # liveness would rest on the PID alone
    alive = worker_liveness(dict(record), pid_alive=dispatch_admission.process_alive)
    if alive is None:
        raise _RoutingMalformed("worker liveness unknown")
    return ("running", True) if alive else ("zombie", False)


def _routing_ticket(
    record: Mapping[str, Any], repos: Mapping[str, Any] | None, monitor: MonitorProjects | None = None,
) -> str | None:
    """The card the task serves (``owner/repo#N``), only when the record is public and not hidden; else None.

    ``record_visibility`` is the one public/private rule telemetry uses: a private record, a private
    ticket source, a ticket outside a registered public repository, or an unreadable registry all
    withhold it. ``none`` (no card recorded) projects as None too.
    """
    ticket = emit.ticket_reference(record.get("ticket"))
    if repos is None or ticket is None or ticket == "none" or emit.record_visibility(record, repos) != emit.PUBLIC:
        return None
    if monitor is not None:
        slug = ticket.partition("#")[0].lower()
        if slug in monitor.hidden_slugs:
            return None
    return ticket


def _routing_project_name(
    record: Mapping[str, Any], repos: Mapping[str, Any] | None, monitor: MonitorProjects | None,
) -> str | None:
    """Configured Monitor display name only for a confirmed public repository association."""
    if repos is None or monitor is None or monitor.reason is not None or emit.record_visibility(record, repos) != emit.PUBLIC:
        return None
    repo_key = record.get("repo")
    project = monitor.named.get(repo_key) if isinstance(repo_key, str) and repo_key not in monitor.hidden else None
    active_slug = monitor.active_slugs.get(repo_key) if isinstance(repo_key, str) else None
    repo = repos.get(repo_key) if isinstance(repo_key, str) else None
    if project is None or repo is None or active_slug is None:
        return None
    if not any(isinstance(s, str) and s.lower() == active_slug for s in getattr(repo, "slugs", ())):
        return None
    return project.name


def _routing_work_description(
    *, kind: str, role: str | None, profile: str | None, risk: str | None,
    project_name: str | None, ticket: str | None,
) -> str:
    """Safe plain-English description built from allowlisted fields only, or 'Work description unavailable'."""
    if kind == "review":
        if not (profile or risk or project_name or ticket):
            return "Work description unavailable"
        desc = f"{profile.capitalize()} review" if profile else "Review"
        if risk:
            desc += f" ({risk} risk)"
        return f"{desc} for {project_name}" if project_name else desc
    mode_word = "write" if kind == "write" else "read-only"
    if role:
        desc = f"{role.replace('_', ' ').capitalize()} ({mode_word})"
        return f"{desc} on {project_name}" if project_name else desc
    lead = "Write work" if kind == "write" else "Read-only work"
    if project_name:
        return f"{lead} on {project_name}"
    return f"{lead} for {ticket}" if ticket else "Work description unavailable"


def _routing_decision(
    record: Mapping[str, Any], *, now: datetime, repos: Mapping[str, Any] | None = None,
    monitor: MonitorProjects | None = None, read_model: _RoutingLabelReader = panel_values.model,
    codex_chooser: _RoutingLabelReader = _routing_codex_chooser,
) -> dict[str, Any] | None:
    """One allowlisted row, or None outside the window; raises ``_RoutingMalformed`` for an unreadable record.

    Rows carry ids, labels, model names and fixed words only, never paths, prompts or free text.
    ``repos`` is the fleet registry the public-ticket rule reads; None withholds every ticket.
    """
    # A refused start is recorded under its own id and names the asked-for id; any other record is its task id.
    refusal, cli_record = _routing_refusal(record)
    raw_id = (record.get("requested_task_id") or record.get("task_id")) if cli_record else record.get("task_id")
    started = _routing_started(record.get("started_at"))
    if not isinstance(raw_id, str) or not raw_id or started is None:
        raise _RoutingMalformed("task id or start time unreadable")
    age_s = (now - started).total_seconds()
    if age_s > ROUTING_WINDOW_S:
        return None
    if age_s < -ROUTING_FUTURE_SKEW_S:
        raise _RoutingMalformed("start time in the future")
    mode = record.get("mode")
    if not isinstance(mode, str) or mode not in _ROUTING_MODES:
        raise _RoutingMalformed("mode unreadable")  # the kind of work, and so its admission, is unknown
    review = review_typed(dict(record))
    write = mode in dispatch_admission.WRITE_CAPABLE_MODES
    model = read_model(record.get("model"))
    pool = _routing_pool(record, model, refusal, cli_record)
    status, live = _routing_status(record, now=now)
    raw_risk = record.get("review_risk")
    kind = "review" if review else "write" if write else "read_only"
    role = panel_values.choice(record.get("research_role"), _ROUTING_ROLES)
    profile = panel_values.choice(record.get("review_profile"), _ROUTING_PROFILES) if review else None
    risk = raw_risk if review and isinstance(raw_risk, str) and raw_risk in _ROUTING_RISKS else None
    ticket = _routing_ticket(record, repos, monitor)
    project_name = _routing_project_name(record, repos, monitor)
    return {
        "task_id": panel_values.task_reference(raw_id),  # None: withheld by the public task-reference policy
        "ticket": ticket,  # the card in words; None: none recorded or not public
        "project_name": project_name,  # configured public display name only for confirmed work associations
        "work_description": _routing_work_description(
            kind=kind, role=role, profile=profile, risk=risk, project_name=project_name, ticket=ticket,
        ),
        "started_at": _routing_iso_z(started),
        "kind": kind,
        "role": role,
        "profile": profile,
        "risk": risk,
        "author_model": read_model(record.get("review_author_model")) if review else None,
        "model": model,
        "effort": panel_values.choice(record.get("effort"), VALID_CODEX_EFFORTS),
        "pool": pool,
        "pool_label": _ROUTING_POOL_LABELS.get(pool or ""),
        # The dispatch caller names the model; a review record does not prove the resolver picked it.
        "model_by": "not_recorded" if review else "brief",
        "account_by": _routing_account_by(record, pool, codex_chooser),
        "admission": _routing_admission(record, write=write, refusal=refusal),
        "status": status,
        "live": live,
        "substitution": _routing_substitution(record, model, read_model),
        "parent_task_id": panel_values.task_reference(record.get("parent_task_id")),
    }


def _routing_lane_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    admission = Counter(row["admission"]["state"] for row in rows)
    return {
        "total": len(rows),
        "by_model": dict(Counter(row["model"] or "unknown" for row in rows)),
        "by_pool": dict(Counter(row["pool_label"] or "pool not recorded" for row in rows)),
        "by_account_chooser": dict(Counter(row["account_by"] or "not_recorded" for row in rows if row["pool"])),
        "admission": {
            state: admission.get(state, 0)
            for state in ("admitted", "forced", "deferred", "refused", "not_checked", "unknown")
        },
        "substitutions": sum(1 for row in rows if row["substitution"]),
        "live": sum(1 for row in rows if row["live"]),
    }


def _routing_listing(tasks_dir: Path) -> tuple[list[Path], str | None]:
    """Admission's own strict enumeration of the store: a listing fault is a typed reason, never an empty store."""
    try:
        return dispatch_admission.scan_record_candidates(tasks_dir), None
    except FileNotFoundError:
        return [], "task_records_missing"
    except OSError:
        return [], "task_records_unreadable"


def _routing_store_fault(tasks_dir: Path) -> str | None:
    """Fast per-request readability probe for the task store."""
    try:
        batch = collector_task_batch(tasks_dir)
        if batch is not None:
            error = batch.directories()[tasks_dir].failures.get(tasks_dir)
            if error is not None:
                raise error
            return None
        with os.scandir(tasks_dir) as entries:
            next(entries, None)
        return None
    except FileNotFoundError:
        return "task_records_missing"
    except OSError:
        return "task_records_unreadable"


def routing_decisions(ctx: MonitorContext | None = None) -> dict[str, Any]:
    """Every dispatch and review decision started in the last day.

    A record is written when its task starts, so a file last written before the
    window holds no decision in it and is not read. A store that cannot be listed
    is ``unknown``; records that cannot be read or parsed are counted, and make
    the result ``partial``.
    """
    now = datetime.now(UTC)
    tasks_dir = delegate_api._tasks_dir(resolve_context(ctx))
    batch = collector_task_batch(tasks_dir)
    listing = batch.directories()[tasks_dir] if batch is not None else None
    unreadable = 0
    if listing is None:
        candidates, fault = _routing_listing(tasks_dir)
        if fault is not None:
            return {"status": "unknown", "reason": fault, "as_of": _routing_iso_z(now)}
    else:
        if error := listing.failures.get(tasks_dir):
            reason = "task_records_missing" if isinstance(error, FileNotFoundError) else "task_records_unreadable"
            return {"status": "unknown", "reason": reason, "as_of": _routing_iso_z(now)}
        candidates = list(listing.files)
        unreadable = len(listing.failures)
    cutoff = now.timestamp() - ROUTING_WINDOW_S
    try:
        repos: Mapping[str, Any] | None = emit.load_fleet_repos()  # once per scan, not per record
    except Exception:  # an unreadable registry withholds tickets; the rows stay readable
        repos = None
    try:
        monitor: MonitorProjects | None = monitor_projects()
    except Exception:
        monitor = None
    read_model = _routing_label_reader(panel_values.model_reader())
    codex_chooser = _routing_label_reader(_routing_codex_chooser)
    rows: list[dict[str, Any]] = []
    for path in candidates:
        try:
            try:
                written = (listing.files[path].info if listing is not None else path.stat()).st_mtime
            except FileNotFoundError:
                continue  # archived or removed since the listing: no longer a hot record
            if written < cutoff:
                continue
            record = read_monitor_task(path, tasks_dir=tasks_dir, display_unknown_schema=True, retain=False)
            if record is None:
                continue  # a foreign file in the store, not a task record
            row = _routing_decision(
                record, now=now, repos=repos, monitor=monitor, read_model=read_model, codex_chooser=codex_chooser,
            )
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            unreadable += 1
            continue
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda row: row["started_at"], reverse=True)
    reviews = [row for row in rows if row["kind"] == "review"]
    return {
        "status": "partial" if unreadable else "ok",
        "reason": "task_records_unreadable" if unreadable else None,
        "as_of": _routing_iso_z(now),
        "window_s": ROUTING_WINDOW_S,
        "total": len(rows),
        "unreadable": unreadable,
        "counts": {
            "brief": _routing_lane_counts([row for row in rows if row["kind"] != "review"]),
            "resolver": _routing_lane_counts(reviews),
        },
        "decisions": rows,
    }


def runtime_recent_outcomes_today(ctx: MonitorContext | None = None, *, unreadable: dict[str, int] | None = None) -> dict[str, int]:
    """Today's per-outcome counts.

    ``unreadable`` receives the strict reader's fault counts (#9924) the same
    way ``lu_machinery.agent_runtime.usage.has_headroom`` exposes them; omitted means the
    counts are computed but not surfaced to the caller.
    """
    counts = {key: 0 for key in _KNOWN_OUTCOMES}
    for record in _iter_usage_records(_today_usage_files(ctx), unreadable):
        outcome = str(record.get("outcome") or "")
        if outcome in counts:
            counts[outcome] += 1
    return counts


def _nested(data: dict[str, Any] | None, *keys: str) -> Any:
    value: Any = data
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


# ---------------------------------------------------------------------
# ACP conversation timeline (#6078)
# ---------------------------------------------------------------------


def _acp_db_path(ctx: MonitorContext) -> Path:
    """Return the configured fleet-comms database without creating it."""
    return message_plane.default_plane_root(repo_root=ctx.roots.state_root) / "comms.sqlite3"


def _open_acp_db_readonly(ctx: MonitorContext) -> SQLiteConnection | None:
    """Open fleet-comms storage read-only, returning ``None`` when unavailable."""
    try:
        db_path = _acp_db_path(ctx)
        if not db_path.is_file():
            return None
        connection = open_readonly(db_path.resolve())
    except (PlaneRootAnchorError, OSError, sqlite3.Error, RuntimeError, ValueError):
        return None
    connection.row_factory = sqlite3.Row
    return connection


def _acp_table_exists(connection: SQLiteConnection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _acp_text(value: Any, *, allowed: frozenset[str] | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or (allowed is not None and normalized not in allowed):
        return None
    return normalized


def _acp_event_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("-", "_")
    normalized = _ACP_EVENT_TYPE_ALIASES.get(normalized, normalized.upper())
    return normalized if normalized in _ACP_EVENT_TYPES else None


def _acp_outcome(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in _ACP_OUTCOMES:
        return normalized
    if normalized == "ok":
        return "succeeded"
    if normalized in {"busy", "orphan"}:
        return "partial"
    if normalized in {"error", "timeout", "rate_limited"}:
        return "failed"
    return None


def _acp_int(value: Any, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _acp_identifier(value: Any) -> str | None:
    """Accept only compact opaque IDs; malformed IDs are never reflected."""
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return None
    if not all(character.isascii() and (character.isalnum() or character in "-_") for character in value):
        return None
    return value


def _acp_discussion_participants(value: Any) -> tuple[str, ...]:
    """Return a privacy-safe enabled participant tuple (2-4 seats), tolerating legacy stored shapes."""
    try:
        decoded = json_depth.loads(value, max_depth=512) if isinstance(value, str) else value
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError):
        decoded = None
    enabled: list[str] = []
    if isinstance(decoded, list):
        for item in decoded:
            if isinstance(item, str) and item in _ACP_ENABLED_PARTICIPANTS and item not in enabled:
                enabled.append(item)
    if _ACP_MIN_PARTICIPANTS <= len(enabled) <= _ACP_MAX_PARTICIPANTS:
        return tuple(enabled)
    return _ACP_LEGACY_PARTICIPANTS


def _acp_timestamp(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        return None
    try:
        return _isoformat_z(parsed)
    except (ValueError, OverflowError):
        return None


def _acp_classification(state: str | None) -> str:
    if state == "COMPLETE":
        return "complete"
    if state in {"PARTIAL", "PARTIAL_COMPLETE"}:
        return "partial"
    if state == "CANCELLED":
        return "cancelled"
    if state == "FAILED":
        return "failed"
    if state == "CREATED":
        return "queued"
    return "running"


def _acp_synthesis_state(events: list[dict[str, Any]], current_state: str | None) -> str:
    states = {state for event in events if isinstance((state := event.get("state")), str) and state}
    event_types = {
        event_type for event in events if isinstance((event_type := event.get("event_type")), str) and event_type
    }
    if current_state == "FAILED":
        return "failed"
    if current_state in {"PARTIAL", "PARTIAL_COMPLETE", "CANCELLED"}:
        return "partial"
    if current_state == "COMPLETE" and (
        "SYNTHESIS" in states
        or "SYNTHESIS_COMPLETE" in event_types
        or "SYNTHESIS_TERMINAL" in event_types
    ):
        return "complete"
    if current_state == "SYNTHESIS" or "SYNTHESIS" in states:
        return "running"
    return "not_started"


def _acp_termination(events: list[dict[str, Any]], current_state: str | None) -> str | None:
    terminal_events = {
        "DUPLICATE_SUPPRESSED": "duplicate_suppressed",
        "BUDGET_EXHAUSTED": "budget_exhausted",
        "DEADLINE_EXCEEDED": "deadline_exceeded",
    }
    for event in reversed(events):
        event_type = event.get("event_type")
        reason = terminal_events.get(event_type) if isinstance(event_type, str) else None
        if reason:
            return reason
    if current_state == "CANCELLED":
        return "cancelled"
    if current_state == "FAILED":
        return "failed"
    return None


def _sanitize_acp_event(
    row: sqlite3.Row, *, allowed_lanes: frozenset[str]
) -> dict[str, Any] | None:
    sequence = _acp_int(row["sequence"])
    state = _acp_text(row["state"], allowed=_ACP_STATES)
    event_type = _acp_event_type(row["event_type"])
    created_at = _acp_timestamp(row["created_at"])
    if sequence is None or state is None or event_type is None or created_at is None:
        return None
    event: dict[str, Any] = {
        "sequence": sequence,
        "event_type": event_type,
        "state": state,
        "created_at": created_at,
    }
    sender = _acp_text(row["sender"], allowed=allowed_lanes)
    recipient = _acp_text(row["recipient"], allowed=allowed_lanes)
    if sender:
        event["sender"] = sender
    if recipient:
        event["recipient"] = recipient
    round_number = _acp_int(row["round"], minimum=1)
    if round_number is not None:
        event["round"] = round_number
    outcome = _acp_outcome(row["outcome"])
    if outcome:
        event["outcome"] = outcome
    duration_ms = _acp_int(row["duration_ms"])
    if duration_ms is not None:
        event["duration_ms"] = duration_ms
    token_count = _acp_int(row["token_count"])
    if token_count is not None:
        event["token_count"] = token_count
    return event


def _acp_events(
    connection: SQLiteConnection,
    conversation_id: str,
    participants: tuple[str, ...],
) -> list[dict[str, Any]]:
    try:
        rows = connection.execute(
            """
            SELECT sequence, event_type, state, sender, recipient, round, outcome,
                   duration_ms, token_count, created_at
            FROM acp_conversation_events
            WHERE conversation_id = ?
            ORDER BY sequence ASC
            LIMIT 500
            """,
            (conversation_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    allowed_lanes = frozenset({"root", "codex", *participants})
    events = [
        event
        for row in rows
        if (event := _sanitize_acp_event(row, allowed_lanes=allowed_lanes)) is not None
    ]
    return events


def _acp_rounds_completed(
    events: list[dict[str, Any]], participants: tuple[str, ...]
) -> int:
    lanes_by_round: dict[int, set[str]] = defaultdict(set)
    for event in events:
        event_type = event.get("event_type")
        if (
            not isinstance(event_type, str)
            or event_type not in _ACP_MESSAGE_EVENTS
            or event.get("outcome") != "succeeded"
        ):
            continue
        round_number = event.get("round")
        if isinstance(round_number, bool) or not isinstance(round_number, int):
            continue
        for lane in (event.get("sender"), event.get("recipient")):
            if isinstance(lane, str) and lane in participants:
                lanes_by_round[round_number].add(lane)
    completed = 0
    for round_number in sorted(lanes_by_round):
        if round_number != completed + 1 or lanes_by_round[round_number] != set(participants):
            break
        completed = round_number
    return completed


def _acp_summary(
    row: sqlite3.Row,
    events: list[dict[str, Any]],
    participants: tuple[str, ...],
) -> dict[str, Any] | None:
    conversation_id = _acp_identifier(row["conversation_id"])
    created_at = _acp_timestamp(row["created_at"])
    rounds_requested = _acp_int(row["rounds_requested"], minimum=1)
    if conversation_id is None or created_at is None or rounds_requested is None:
        return None
    raw_state = events[-1].get("state") if events else "CREATED"
    current_state = raw_state if isinstance(raw_state, str) else None
    deadline_at = _acp_timestamp(row["deadline_at"])
    terminal = current_state in {"COMPLETE", "PARTIAL_COMPLETE", "FAILED", "CANCELLED"}
    deadline = _parse_iso_datetime(deadline_at)
    expired = not terminal and (deadline is None or datetime.now(UTC) > deadline)
    stale_or_unhealthy = expired or current_state is None or current_state in {
        "PARTIAL", "PARTIAL_COMPLETE", "FAILED", "CANCELLED",
    }
    raw_updated = events[-1].get("created_at") if events else created_at
    updated_at = raw_updated if isinstance(raw_updated, str) else created_at
    terminal_event = next(
        (
            event
            for event in reversed(events)
            if event.get("event_type") == "STATE"
            and isinstance(event.get("state"), str)
            and event.get("state") in {"COMPLETE", "PARTIAL_COMPLETE", "FAILED", "CANCELLED"}
        ),
        None,
    )
    terminal_duration = terminal_event.get("duration_ms") if terminal_event else None
    if isinstance(terminal_duration, int):
        duration_ms = terminal_duration
    elif terminal_event:
        start = _parse_iso_datetime(created_at)
        finish = _parse_iso_datetime(terminal_event.get("created_at"))
        duration_ms = max(0, round((finish - start).total_seconds() * 1000)) if start and finish else 0
    else:
        duration_ms = sum(event.get("duration_ms", 0) for event in events)
    terminal_tokens = terminal_event.get("token_count") if terminal_event else None
    total_tokens = (
        terminal_tokens
        if isinstance(terminal_tokens, int)
        else sum(event.get("token_count", 0) for event in events)
    )
    termination = _acp_termination(events, current_state)
    return {
        "conversation_id": conversation_id,
        "current_state": current_state,
        "classification": _acp_classification(current_state),
        "participants": list(participants),
        "rounds_requested": rounds_requested,
        "rounds_completed": _acp_rounds_completed(events, participants),
        "created_at": created_at,
        "deadline_at": deadline_at,
        "expired": expired,
        "stale_or_unhealthy": stale_or_unhealthy,
        "updated_at": updated_at,
        "total_duration_ms": duration_ms,
        "total_tokens": total_tokens,
        "synthesis_state": _acp_synthesis_state(events, current_state),
        "duplicate_suppressed": termination == "duplicate_suppressed",
        "termination_reason": termination,
    }


def _acp_available_connection(ctx: MonitorContext) -> SQLiteConnection | None:
    connection = _open_acp_db_readonly(ctx)
    if connection is None:
        return None
    try:
        if not (_acp_table_exists(connection, "acp_conversations") and _acp_table_exists(connection, "acp_conversation_events")):
            connection.close()
            return None
    except sqlite3.Error:
        connection.close()
        return None
    return connection


def list_acp_conversations(*, limit: int = 50, ctx: MonitorContext) -> dict[str, Any]:
    """Return sanitized active-conversation summaries without touching storage."""
    connection = _acp_available_connection(ctx)
    if connection is None:
        return {"availability": "unavailable", "conversations": []}
    try:
        rows = connection.execute(
            """
            SELECT conversation_id, rounds_requested, participants_json, created_at, deadline_at
            FROM acp_conversations
            ORDER BY created_at DESC, conversation_id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        conversations = []
        for row in rows:
            participants = _acp_discussion_participants(row["participants_json"])
            events = _acp_events(connection, row["conversation_id"], participants)
            summary = _acp_summary(row, events, participants)
            if summary is not None:
                conversations.append(summary)
    except sqlite3.Error:
        return {"availability": "unavailable", "conversations": []}
    finally:
        connection.close()
    return {"availability": "available" if conversations else "empty", "conversations": conversations}


def get_acp_conversation(conversation_id: str, *, ctx: MonitorContext) -> dict[str, Any] | None:
    """Return one sanitized conversation timeline, or ``None`` without details."""
    safe_id = _acp_identifier(conversation_id)
    if safe_id is None:
        return None
    connection = _acp_available_connection(ctx)
    if connection is None:
        return None
    try:
        row = connection.execute(
            "SELECT conversation_id, rounds_requested, participants_json, created_at, deadline_at FROM acp_conversations WHERE conversation_id = ?",
            (safe_id,),
        ).fetchone()
        if row is None:
            return None
        participants = _acp_discussion_participants(row["participants_json"])
        events = _acp_events(connection, safe_id, participants)
        summary = _acp_summary(row, events, participants)
        return {**summary, "events": events} if summary is not None else None
    except sqlite3.Error:
        return None
    finally:
        connection.close()


_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
MONITOR_ALLOWED_HOSTS_ENV = "LU_MONITOR_ALLOWED_HOSTS"
MONITOR_PRIVATE_GATE_KEY_FILE_ENV = "LU_MONITOR_PRIVATE_GATE_KEY_FILE"
MONITOR_PRIVATE_GATE_HOST_ENV = "LU_MONITOR_PRIVATE_GATE_HOST"
PRIVATE_GATE_HEADER = "x-lu-private-gate"
PRIVATE_GATE_READ_PATHS = ("/api/monitor/brief/v1",)
_PRIVATE_GATE_METHODS = ("GET", "HEAD")
_PRIVATE_GATE_KEY_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_LOOPBACK_HOST_ALIASES: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_HOST_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$")
_HTTP_PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$")


def _format_http_authority(authority_host: str, port: int | None, *, default_port: int = 80) -> str:  # not-a-parameter: WHATWG default scheme port
    """Format a canonical authority, omitting ``default_port`` (WHATWG)."""
    if port is None or port == default_port:
        return authority_host
    return f"{authority_host}:{port}"


def _parse_http_port(raw_port: str) -> int | None:
    if not _HTTP_PORT_RE.fullmatch(raw_port):
        return None
    port = int(raw_port)
    return port if 1 <= port <= 65535 else None


def _parse_configured_allowed_host(entry: str, *, default_port: int = 80) -> str | None:  # not-a-parameter: WHATWG default scheme port
    """Validate and canonicalize one configured ``host[:port]`` authority."""
    if not entry or any(ord(ch) <= 0x20 or ord(ch) >= 0x7F or ch in "/?#@\\%*" for ch in entry):
        return None
    port: int | None = None
    if entry.startswith("["):
        close = entry.find("]")
        if close <= 1:
            return None
        inner = entry[1:close]
        rest = entry[close + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port = _parse_http_port(rest[1:])
            if port is None:
                return None
        try:
            ipv6 = ipaddress.IPv6Address(inner)
        except ValueError:
            return None
        if ipv6.scope_id is not None:
            return None
        authority_host = f"[{_whatwg_ipv6_serialize(ipv6)}]"
        return _format_http_authority(authority_host, port, default_port=default_port)

    if "[" in entry or "]" in entry or entry.count(":") > 1:
        return None
    if ":" in entry:
        raw_host, port_str = entry.split(":", 1)
        port = _parse_http_port(port_str)
        if port is None:
            return None
    else:
        raw_host = entry

    try:
        ipv4: ipaddress.IPv4Address | None = ipaddress.IPv4Address(raw_host)
    except ValueError:
        ipv4 = None
    if ipv4 is not None:
        if raw_host != ipv4.compressed:
            return None
        return _format_http_authority(ipv4.compressed, port, default_port=default_port)

    lowered = raw_host.lower()
    if not lowered or len(lowered) > 253:
        return None
    labels = lowered.split(".")
    if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        return None
    if _NUMERIC_HOST_LABEL_RE.fullmatch(labels[-1]):
        return None
    return _format_http_authority(lowered, port, default_port=default_port)


def _configured_private_gate() -> tuple[str, bytes] | None:
    """Load the configured private-gate host and owner-only 64-hex secret file, or ``None``."""
    raw_host, raw_key_file = os.environ.get(MONITOR_PRIVATE_GATE_HOST_ENV), os.environ.get(MONITOR_PRIVATE_GATE_KEY_FILE_ENV)
    host = _parse_configured_allowed_host(raw_host, default_port=443) if raw_host else None  # not-a-parameter: HTTPS default port
    if host is None or not raw_key_file or "\x00" in raw_key_file or not os.path.isabs(raw_key_file):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(raw_key_file, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o7077) or not (64 <= st.st_size <= 66):  # not-a-parameter: 64-hex secret plus optional CRLF
            return None
        text = os.read(fd, 67).decode("ascii")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)
    text = text[:-2] if text.endswith("\r\n") else text[:-1] if text.endswith("\n") else text
    return (host, text.encode("ascii")) if _PRIVATE_GATE_KEY_RE.fullmatch(text) else None


def _configured_allowed_body_read_hosts() -> frozenset[str] | None:
    """Parse ``LU_MONITOR_ALLOWED_HOSTS``; return ``None`` if any entry is malformed."""
    raw = os.environ.get(MONITOR_ALLOWED_HOSTS_ENV)
    if raw is None or raw == "":
        return frozenset()
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw):
        return None
    allowed: set[str] = set()
    for part in raw.split(","):
        parsed = _parse_configured_allowed_host(part.strip(" "))
        if parsed is None:
            return None
        allowed.add(parsed)
    return frozenset(allowed)


def _loopback_allowed_hosts(listener_host: str, listener_port: int) -> frozenset[str]:
    """Return canonical loopback HTTP Host authorities for the bound loopback port."""
    hosts = {listener_host, *_LOOPBACK_HOST_ALIASES}
    return frozenset(_format_http_authority(host, listener_port) for host in hosts)


def _is_loopback_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    # ipaddress.{IPv4,IPv6}Address.is_loopback is a boolean property, not a method.
    return address.is_loopback or bool(mapped and mapped.is_loopback)  # nosemgrep: python.lang.maintainability.is-function-without-parentheses


def _direct_loopback_peer(request: Request) -> bool:
    """Accept only a direct loopback peer addressed through a loopback host without forwarding headers."""
    if any((n := raw.decode("latin-1").strip().lower()) == "forwarded" or n.startswith("x-forwarded-") for raw, _ in request.headers.raw):
        return False
    url_host = request.url.hostname
    if not _is_loopback_peer(request) or not isinstance(url_host, str):
        return False
    try:
        return url_host == "localhost" or _is_loopback_ip(ipaddress.ip_address(url_host))  # not-a-parameter: loopback's name
    except ValueError:
        return False


def _whatwg_ipv6_serialize(address: ipaddress.IPv6Address) -> str:
    """Serialize an IPv6 address using the WHATWG URL Standard IPv6 serializer.

    Browsers serialize IPv4-mapped IPv6 addresses as hex hextets
    (``::ffff:7f00:1``) rather than Python's dotted-quad form
    (``::ffff:127.0.0.1``).
    """
    value = int(address)
    pieces = [(value >> (16 * (7 - index))) & 0xFFFF for index in range(8)]
    best_start = -1
    best_len = 1
    cur_start = -1
    cur_len = 0
    for index, piece in enumerate(pieces):
        if piece == 0:
            if cur_start == -1:
                cur_start = index
                cur_len = 1
            else:
                cur_len += 1
            if cur_len > best_len:
                best_start = cur_start
                best_len = cur_len
        else:
            cur_start = -1
            cur_len = 0
    compress = best_start if best_len > 1 else None
    out: list[str] = []
    ignore0 = False
    for index, piece in enumerate(pieces):
        if ignore0 and piece == 0:
            continue
        if ignore0:
            ignore0 = False
        if compress == index:
            out.append("::" if index == 0 else ":")
            ignore0 = True
            continue
        out.append(f"{piece:x}")
        if index != 7:
            out.append(":")
    return "".join(out)


def _bound_acp_listener(request: Request) -> tuple[str, int] | None:
    """Return ``(authority_host, port)`` for the local loopback HTTP listener.

    Reads the accepted connection's local interface and effective port from ASGI
    ``scope["server"]`` (which Uvicorn populates from ``socket.getsockname()``,
    independent of HTTP headers), so alternate loopback ports (such as
    ``launchd_supervisor start --port``) and IPv6 / IPv4-mapped loopback listeners
    authorize their own bound port without extra launcher plumbing. Fails closed
    (returns ``None``) if ``scope["server"]`` is absent, malformed, or
    non-loopback.
    """
    server = request.scope.get("server")
    if not isinstance(server, (tuple, list)) or len(server) != 2:
        return None
    raw_host, raw_port = server
    if (
        not isinstance(raw_host, str)
        or not isinstance(raw_port, int)
        or isinstance(raw_port, bool)
        or not (1 <= raw_port <= 65535)
    ):
        return None
    if not raw_host or any(ord(ch) <= 0x20 or ord(ch) >= 0x7F or ch in "/?#@\\%" for ch in raw_host):
        return None
    if raw_host.startswith("[") or raw_host.endswith("]"):
        if not (raw_host.startswith("[") and raw_host.endswith("]")):
            return None
        try:
            address: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.IPv6Address(raw_host[1:-1])
        except ValueError:
            return None
    else:
        try:
            address = ipaddress.ip_address(raw_host)
        except ValueError:
            return None
    if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
        return None
    if not _is_loopback_ip(address):
        return None
    if isinstance(address, ipaddress.IPv6Address):
        authority_host = f"[{_whatwg_ipv6_serialize(address)}]"
    else:
        authority_host = address.compressed
    return authority_host, raw_port


def _browser_header_access_refusal(
    request: Request, hosts: list[str], *, private_host: str | None = None, proxied_https: bool = False
) -> str | None:
    origins = request.headers.getlist("origin")
    if origins:
        if private_host is not None:
            if len(origins) != 1 or origins[0] != f"https://{private_host}":
                return "invalid_origin"
        elif proxied_https:
            if len(origins) != 1 or len(hosts) != 1 or origins[0] != f"https://{hosts[0]}":
                return "invalid_origin"
        else:
            scheme = request.scope.get("scheme")
            if len(origins) != 1 or len(hosts) != 1 or not isinstance(scheme, str) or scheme not in {"http", "https"}:
                return "invalid_origin"
            if origins[0] != f"{scheme}://{hosts[0]}":
                return "invalid_origin"
    fetch_sites = request.headers.getlist("sec-fetch-site")
    if fetch_sites and (len(fetch_sites) != 1 or fetch_sites[0] not in _ALLOWED_FETCH_SITES):
        return "cross_site_request"
    return None


def _monitor_host_access_refusal(
    hosts: list[str], listener: tuple[str, int], *, private_host: str | None = None
) -> str | None:
    configured_hosts = _configured_allowed_body_read_hosts()
    if configured_hosts is None:
        return "invalid_allowed_hosts_config"
    allowed_hosts = _loopback_allowed_hosts(*listener) | (
        {private_host} if private_host is not None else configured_hosts
    )
    if len(hosts) != 1 or hosts[0] not in allowed_hosts:
        return "invalid_host"
    return None


def _is_loopback_peer(request: Request) -> bool:
    client_host = request.client.host if request.client else None
    if not isinstance(client_host, str):
        return False
    try:
        client_address = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    return not (isinstance(client_address, ipaddress.IPv6Address) and client_address.scope_id is not None) and _is_loopback_ip(client_address)


def _authorized_private_gate_host(request: Request) -> str | None:
    path, raw_path = request.scope.get("path"), request.scope.get("raw_path")
    if (
        not isinstance(path, str) or path not in PRIVATE_GATE_READ_PATHS
        or request.scope.get("method") not in _PRIVATE_GATE_METHODS or request.scope.get("scheme") != "http"
        or (raw_path is not None and raw_path != path.encode("ascii"))
        or request.scope.get("query_string") or request.scope.get("root_path") or not _is_loopback_peer(request)
    ):
        return None
    f_hosts, f_protos, secrets = [], [], []
    for raw_name, raw_value in request.headers.raw:
        name = raw_name.decode("latin-1").strip().lower()
        if name == "forwarded":
            return None
        if name == "x-forwarded-host":
            f_hosts.append(raw_value.decode("latin-1"))
        elif name == "x-forwarded-proto":
            f_protos.append(raw_value.decode("latin-1"))
        elif name == PRIVATE_GATE_HEADER:
            secrets.append(raw_value)
    if len(secrets) != 1 or len(f_hosts) != 1 or f_protos != ["https"] or (configured := _configured_private_gate()) is None:
        return None
    private_host, expected_secret = configured
    return private_host if hmac.compare_digest(secrets[0], expected_secret) and f_hosts[0] == private_host else None


def _is_loopback_proxied_https(request: Request) -> bool:
    if request.scope.get("scheme") != "http" or not _is_loopback_peer(request):
        return False
    protos = [v.decode("latin-1") for k, v in request.headers.raw if k.decode("latin-1").strip().lower() == "x-forwarded-proto"]
    return protos == ["https"]


def browser_request_access_refusal(request: Request) -> str | None:
    """Require a local listener and accepted Host, checking browser headers when present."""
    listener = _bound_acp_listener(request)
    if listener is None:
        return "invalid_listener"
    hosts = request.headers.getlist("host")
    private_host = _authorized_private_gate_host(request)
    proxied_https = private_host is None and _is_loopback_proxied_https(request)
    return _monitor_host_access_refusal(hosts, listener, private_host=private_host) or _browser_header_access_refusal(
        request, hosts, private_host=private_host, proxied_https=proxied_https
    )


def local_body_read_access_refusal(request: Request) -> str | None:
    """Shared guard for all body-bearing Monitor routes; returns a typed refusal reason or ``None``.

    Returns ``None`` only when:
    - the bound ASGI listener in ``scope["server"]`` is a valid loopback HTTP listener,
    - no ``Forwarded`` or ``X-Forwarded-*`` header is present (unless the configured
      private-gate exception matches ``PRIVATE_GATE_READ_PATHS``),
    - ``request.client`` is a direct loopback IP,
    - the request scheme is ``http``,
    - ``LU_MONITOR_ALLOWED_HOSTS`` (if set) parses cleanly without malformed entries,
    - exactly one raw ``Host`` matches a bound loopback alias or an entry from
      ``LU_MONITOR_ALLOWED_HOSTS`` (or the private-gate host when that exception holds),
    - any ``Origin`` header is singular and matches ``http://<Host>`` (or ``https://<private-gate host>``), and
    - any ``Sec-Fetch-Site`` header is singular and in ``{"same-origin", "none"}``.
    """
    listener = _bound_acp_listener(request)
    if listener is None:
        return "invalid_listener"
    hosts: list[str] = []
    has_forwarding = False
    for raw_name, raw_value in request.headers.raw:
        name = raw_name.decode("latin-1").strip().lower()
        if name == "forwarded" or name.startswith("x-forwarded-"):
            has_forwarding = True
        elif name == "host":
            hosts.append(raw_value.decode("latin-1"))

    if has_forwarding and request.scope.get("path") not in PRIVATE_GATE_READ_PATHS:
        return "forwarding_header_present"
    if not _is_loopback_peer(request):
        return "non_loopback_peer"
    if request.scope.get("scheme") != "http":
        return "invalid_scheme"
    private_host = _authorized_private_gate_host(request) if has_forwarding else None
    if has_forwarding and private_host is None:
        return "forwarding_header_present"
    return _monitor_host_access_refusal(hosts, listener, private_host=private_host) or _browser_header_access_refusal(
        request, hosts, private_host=private_host
    )


def local_body_read_refusal_response(request: Request) -> JSONResponse | None:
    """Return a ``no-store`` HTTP 403 refusal response from the shared body-read guard, or ``None``."""
    refusal = local_body_read_access_refusal(request)
    if refusal is None:
        return None
    return monitor_access_refusal_response(refusal)


def monitor_access_refusal_response(refusal: str) -> JSONResponse:
    """Report a typed Monitor request refusal without caching it."""
    return JSONResponse(
        status_code=403,
        content={"detail": "Forbidden", "reason": refusal},
        headers={"Cache-Control": "no-store"},
    )


# Backward-compatible alias for tests and callers; never duplicate the guard implementation.
_acp_transcript_access_refusal = local_body_read_access_refusal


def _try_acquire_acp_transcript_slot() -> bool:
    """Acquire one transcript concurrency semaphore slot without blocking."""
    global _ACP_TRANSCRIPT_ACTIVE_READS
    with _ACP_TRANSCRIPT_CONCURRENCY_LOCK:
        limit = int(_ACP_TRANSCRIPT_MAX_CONCURRENCY)
        active = _ACP_TRANSCRIPT_ACTIVE_READS
        if limit <= 0 or active >= limit:
            return False
        _ACP_TRANSCRIPT_ACTIVE_READS = active + 1
        return True


def _release_acp_transcript_slot() -> None:
    """Release one previously acquired transcript concurrency semaphore slot."""
    global _ACP_TRANSCRIPT_ACTIVE_READS
    with _ACP_TRANSCRIPT_CONCURRENCY_LOCK:
        if _ACP_TRANSCRIPT_ACTIVE_READS > 0:
            _ACP_TRANSCRIPT_ACTIVE_READS -= 1


def _is_sqlite_busy_error(exc: sqlite3.Error) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _acp_allowed_producers(allowed_lanes: frozenset[str]) -> frozenset[str]:
    """Return the exact slice-1 producer allowlist: ``acpx-discuss:<lane>`` and ``authority-message``."""
    return frozenset({*(f"acpx-discuss:{lane}" for lane in allowed_lanes), *_ACP_TRANSCRIPT_AUTHORITY_PRODUCERS})


class _AcpRedactionDepthExceeded(Exception):
    """Structured body exceeded redaction container or nested-JSON depth bounds."""


class _AcpBodyEncodingError(Exception):
    """Structured body could not be safely re-serialized or UTF-8 encoded after redaction."""


_ACP_JSON_FLOAT_RE = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)$"
)


def _redact_and_sanitize_plain_text(value: str) -> str:
    """Run server-side ``redact_text`` then ``sanitize_text`` on plain text (IDs, labels, prose)."""
    redacted = redact_text(value)
    return sanitize_text("" if redacted is None else redacted)


def _is_redacted_json_key(key: str) -> bool:
    """Return True iff ``secret_redactor.redact_value`` classifies ``key`` as a secret key."""
    return bool(redact_value({key: None}).get(key) == REDACTION)


class _AcpJsonObject(list):
    """Every member of one decoded JSON object as ``(key, value)`` pairs, in order, duplicates kept.

    Redaction validates every member, including one that a secret key or a later duplicate key
    discards, before it builds the served object.
    """


def _acp_json_too_deep(value: Any, max_depth: int) -> bool:
    """True when objects and arrays in ``value`` nest past ``max_depth``, counting every member."""
    pending: list[tuple[Any, int]] = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, _AcpJsonObject):
            children = [member for _, member in item]
        elif isinstance(item, list):
            children = item
        else:
            continue
        if level > max_depth:
            return True
        pending.extend((child, level + 1) for child in children)
    return False


def _redact_and_sanitize_json_value(value: Any, *, depth: int) -> Any:
    """Recursively redact and path-sanitize JSON containers and leaves, including nested JSON strings."""
    if isinstance(value, str):
        return _redact_and_sanitize_text(value, _depth=depth + 1)
    if isinstance(value, _AcpJsonObject):
        cleaned: dict[str, Any] = {}
        served_keys: dict[str, str] = {}
        next_suffix: dict[str, int] = {}
        for raw_key, item in value:
            cleaned_key = _redact_and_sanitize_text(raw_key, _depth=depth + 1)
            # Validate every member before a secret key or a later duplicate key discards it.
            cleaned_item = _redact_and_sanitize_json_value(item, depth=depth)
            if _is_redacted_json_key(raw_key) or _is_redacted_json_key(cleaned_key):
                cleaned_item = REDACTION
            served_key = served_keys.get(raw_key)
            if served_key is None:
                # Distinct keys that redact to the same text keep distinct members: "#2", "#3", ...
                # Each cleaned key resumes from its next free suffix, so collisions cost linear time.
                served_key, suffix = cleaned_key, next_suffix.get(cleaned_key, 2)
                while served_key in cleaned:
                    served_key, suffix = f"{cleaned_key}#{suffix}", suffix + 1
                next_suffix[cleaned_key] = suffix
                served_keys[raw_key] = served_key
            cleaned[served_key] = cleaned_item  # a repeated raw key keeps JSON's last-member value
        return cleaned
    if isinstance(value, list):
        return [_redact_and_sanitize_json_value(item, depth=depth) for item in value]
    return value


def _redact_and_sanitize_text(value: str, *, _depth: int = 0) -> str:
    """Run server-side ``redact_text`` then ``sanitize_text`` (secrets and filesystem paths only).

    Classification: only text that is one complete JSON object, array or string (after JSON
    whitespace) takes the structured path; every other text, whatever it starts with, takes the
    plain-text path. A standalone JSON number or constant is the one exception: a non-finite one
    (``NaN``, ``Infinity``, ``1e309``) raises ``_AcpBodyEncodingError``, and a finite one, including
    an integer of any length, stays plain text.

    The structured path decodes objects, arrays and JSON-string wrappers recursively across string
    leaves and object keys up to ``_ACP_TRANSCRIPT_JSON_REDACT_MAX_DEPTH``, redacts them
    structurally (``secret_redactor`` key/text rules and ``opsec_sanitize``), and re-serializes them
    so JSON delimiters are preserved and JSON escapes cannot conceal secrets or paths. The parser's
    number hooks never raise, so a syntax error always reaches ``JSONDecodeError`` and the plain-text
    path. A parsed document fails closed: container depth above 64 or nested-JSON depth above the cap
    raises ``_AcpRedactionDepthExceeded``; a non-finite number or an integer too long to convert,
    anywhere in it (including under redacted or overwritten duplicate keys), and a decoded lone
    surrogate raise ``_AcpBodyEncodingError``. Text nested more than ``json_depth.MAX_DEPTH_CEILING``
    levels before its first syntax error cannot be classified by the bounded parser and raises
    ``_AcpRedactionDepthExceeded``. Every member of a parsed object is validated, including one a
    secret key or a later duplicate key discards, and distinct keys that redact to the same text
    are served as distinct members. Any text containing a lone surrogate, at any level, raises
    ``_AcpBodyEncodingError``.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _AcpBodyEncodingError() from None
    stripped = value.strip(_ACP_JSON_WHITESPACE)
    if stripped in {"NaN", "Infinity", "-Infinity"} or (
        stripped and _ACP_JSON_FLOAT_RE.fullmatch(stripped) is not None
    ):
        if not math.isfinite(float(stripped)):
            raise _AcpBodyEncodingError()
        return _redact_and_sanitize_plain_text(value)
    if stripped and stripped[0] in '{["':
        saw_unconvertible_number = False

        def _parse_json_float(raw: str) -> float:
            nonlocal saw_unconvertible_number
            number = float(raw)
            if not math.isfinite(number):
                saw_unconvertible_number = True
            return number

        def _parse_json_int(raw: str) -> int:
            nonlocal saw_unconvertible_number
            try:
                return int(raw)
            except ValueError:  # longer than sys.get_int_max_str_digits()
                saw_unconvertible_number = True
                return 0

        def _parse_json_constant(_raw: str) -> float:
            nonlocal saw_unconvertible_number
            saw_unconvertible_number = True
            return 0.0

        try:
            parsed = json_depth.loads(
                stripped,
                max_depth=json_depth.MAX_DEPTH_CEILING,
                parse_float=_parse_json_float,
                parse_int=_parse_json_int,
                parse_constant=_parse_json_constant,
                object_pairs_hook=_AcpJsonObject,
            )
        except RecursionError:
            raise _AcpRedactionDepthExceeded() from None
        except json.JSONDecodeError:
            return _redact_and_sanitize_plain_text(value)
        except (TypeError, ValueError):
            raise _AcpBodyEncodingError() from None
        if _acp_json_too_deep(parsed, _ACP_TRANSCRIPT_JSON_REDACT_MAX_CONTAINER_DEPTH):
            raise _AcpRedactionDepthExceeded()
        if saw_unconvertible_number:
            raise _AcpBodyEncodingError()
        if _depth >= _ACP_TRANSCRIPT_JSON_REDACT_MAX_DEPTH:
            raise _AcpRedactionDepthExceeded()
        try:
            cleaned = sanitize_document(_redact_and_sanitize_json_value(parsed, depth=_depth))
            serialized = json.dumps(cleaned, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except RecursionError:
            raise _AcpRedactionDepthExceeded() from None
        except (TypeError, ValueError):
            raise _AcpBodyEncodingError() from None
        return serialized
    return _redact_and_sanitize_plain_text(value)


class _AcpBackendUnavailable(Exception):
    """Internal typed backend failure; reason is a closed static code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _acp_json_bytes(value: Any) -> bytes:
    """Serialize identically to Starlette's ``JSONResponse.render()``."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _acp_transcript_participants(value: Any) -> tuple[tuple[str, ...] | None, str | None]:
    """Validate stored ACP participants strictly (2-4 unique enabled seats) for transcript reads."""
    if not isinstance(value, str):
        return None, "malformed_participants"
    try:
        decoded = json_depth.loads(value, max_depth=512)
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return None, "malformed_participants"
    if not isinstance(decoded, list):
        return None, "malformed_participants"
    enabled: list[str] = []
    for item in decoded:
        if not isinstance(item, str) or item not in _ACP_ENABLED_PARTICIPANTS or item in enabled:
            return None, "malformed_participants"
        enabled.append(item)
    if not (_ACP_MIN_PARTICIPANTS <= len(enabled) <= _ACP_MAX_PARTICIPANTS):
        return None, "malformed_participants"
    return tuple(enabled), None


def _open_acp_transcript_store(ctx: MonitorContext) -> tuple[Path, SQLiteConnection]:
    """Open the Fleet Comms SQLite store read-only for transcript reads, or raise a typed backend failure."""
    try:
        authority = resolve_authority(StoreId.FLEET_COMMS)
    except (ControlPlaneError, OSError, RuntimeError, ValueError):
        raise _AcpBackendUnavailable("store_root_unavailable") from None
    if authority is Authority.PG:
        raise _AcpBackendUnavailable("authority_unsupported_component")
    try:
        plane_root = message_plane.default_plane_root(repo_root=ctx.roots.state_root).resolve()
    except (PlaneRootAnchorError, OSError, RuntimeError, ValueError):
        raise _AcpBackendUnavailable("store_root_unavailable") from None
    db_path = plane_root / "comms.sqlite3"
    try:
        if not db_path.is_file():
            raise _AcpBackendUnavailable("store_unavailable")
        connection = cast(
            SQLiteConnection,
            open_readonly(db_path, timeout=_ACP_TRANSCRIPT_SQLITE_TIMEOUT_S),
        )
    except _AcpBackendUnavailable:
        raise
    except sqlite3.Error as exc:
        raise _AcpBackendUnavailable("store_busy" if _is_sqlite_busy_error(exc) else "store_unavailable") from None
    except (OSError, RuntimeError, ValueError):
        raise _AcpBackendUnavailable("store_unavailable") from None
    connection.row_factory = sqlite3.Row
    try:
        has_tables = all(
            _acp_table_exists(connection, table)
            for table in (
                "acp_conversations",
                "acp_conversation_events",
                "comms_messages",
                "artifacts",
                "message_artifacts",
            )
        )
    except sqlite3.Error as exc:
        connection.close()
        raise _AcpBackendUnavailable("store_busy" if _is_sqlite_busy_error(exc) else "store_unavailable") from None
    if not has_tables:
        connection.close()
        raise _AcpBackendUnavailable("schema_unavailable")
    try:
        cas_fd = _open_acp_cas_sha256_dir(plane_root)
    except _AcpBackendUnavailable:
        connection.close()
        raise
    os.close(cas_fd)
    return plane_root, connection


def _open_acp_cas_sha256_dir(plane_root: Path) -> int:
    """Open and verify ``plane_root/blobs/sha256`` without following symlinks, raising typed 503 on failure.

    A request returns 404 only after a lookup that proves the store directory is usable
    (opened, searchable, readable) and the id is absent; any ``OSError`` while proving
    usability (``EACCES``, ``EPERM``, ``ENOTDIR``, ``ELOOP``, ``EIO``, ``ENOENT`` of the
    directory itself, and unusable mode ``0000``/``0100``/``0200``/``0400`` variants, while
    read-only searchable ``0500`` remains usable) maps to 503 ``blob_store_unavailable`` with
    no exception text.
    """
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    try:
        parent_fd = os.open(plane_root, os.O_RDONLY | os.O_DIRECTORY | cloexec)
    except OSError:
        raise _AcpBackendUnavailable("blob_store_unavailable") from None
    try:
        for part in ("blobs", "sha256"):
            try:
                next_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            except OSError:
                raise _AcpBackendUnavailable("blob_store_unavailable") from None
            os.close(parent_fd)
            parent_fd = next_fd
        try:
            os.stat(".", dir_fd=parent_fd)
        except OSError:
            raise _AcpBackendUnavailable("blob_store_unavailable") from None
        return parent_fd
    except BaseException:
        os.close(parent_fd)
        raise


def _open_acp_blob_no_follow(plane_root: Path, sha256: str) -> int:
    """Open a CAS blob file under ``plane_root/blobs/sha256/<aa>/<sha256>`` without following symlinks.

    Any error (including missing) on shared CAS root directories (``plane_root``, ``blobs``,
    ``blobs/sha256``) and any non-missing error on the shard directory raises
    ``_AcpBackendUnavailable``; a missing shard or leaf component raises ``FileNotFoundError``;
    leaf-file ``OSError`` propagates.
    """
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    parent_fd = _open_acp_cas_sha256_dir(plane_root)
    try:
        try:
            shard_fd = os.open(sha256[:2], dir_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError:
            raise _AcpBackendUnavailable("blob_store_unavailable") from None
        os.close(parent_fd)
        parent_fd = shard_fd
        return os.open(sha256, file_flags, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def _acp_artifact_is_expired(connection: SQLiteConnection, artifact_id: str) -> bool:
    """Re-read ``artifacts.retention_class`` to detect retention expiry including the mark/unlink race."""
    row = connection.execute(
        "SELECT retention_class FROM artifacts WHERE artifact_id = ?",
        (artifact_id,),
    ).fetchone()
    if row is None:
        return False
    retention_class = row["retention_class"]
    return isinstance(retention_class, str) and retention_class.startswith(RETENTION_EXPIRED_PREFIX)


def _acp_digest_is_expired(connection: SQLiteConnection, sha256_lower: str) -> bool:
    """Check whether any ``artifacts`` row matching ``sha256_lower`` carries the retention expiry marker."""
    rows = connection.execute(
        "SELECT retention_class FROM artifacts WHERE LOWER(sha256) = ?",
        (sha256_lower,),
    ).fetchall()
    return any(
        isinstance(row["retention_class"], str) and row["retention_class"].startswith(RETENTION_EXPIRED_PREFIX)
        for row in rows
    )


def _acp_inline_body_digest(value: Any) -> str | None:
    """Compute SHA-256 of an inline string solely for expired-digest detection; never serves inline text."""
    if not isinstance(value, str):
        return None
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        return None
    if len(encoded) > _ACP_TRANSCRIPT_MAX_BODY_BYTES:
        return None
    return hashlib.sha256(encoded).hexdigest()


def _read_acp_artifact_body(
    connection: SQLiteConnection,
    plane_root: Path,
    artifact_id: str,
    *,
    content_sha256: Any,
    allowed_producers: frozenset[str],
) -> tuple[str, str | None, str | None, str | None]:
    """Read an allowlisted, integrity-checked, redacted CAS body, withholding off-list or expired blobs."""
    artifact_row = connection.execute(
        "SELECT sha256, bytes, producer, retention_class FROM artifacts WHERE artifact_id = ?",
        (artifact_id,),
    ).fetchone()
    if artifact_row is None:
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "artifact_row_missing", None, None

    retention_class = artifact_row["retention_class"]
    if not isinstance(retention_class, str):
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "artifact_metadata_corrupt", None, None

    producer = artifact_row["producer"]
    if not isinstance(producer, str):
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "artifact_metadata_corrupt", None, None
    if producer not in allowed_producers:
        return _ACP_TRANSCRIPT_STATE_WITHHELD, "producer_not_allowlisted", None, None

    if retention_class.startswith(RETENTION_EXPIRED_PREFIX):
        return _ACP_TRANSCRIPT_STATE_BODY_EXPIRED, "body_expired", None, None

    raw_sha = artifact_row["sha256"]
    if not isinstance(raw_sha, str) or not _ACP_SHA256_RE.fullmatch(raw_sha.lower()):
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "artifact_metadata_corrupt", None, None
    sha256 = raw_sha.lower()

    if content_sha256 is not None and (not isinstance(content_sha256, str) or content_sha256.lower() != sha256):
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "content_digest_mismatch", None, None

    declared_bytes = artifact_row["bytes"]
    if isinstance(declared_bytes, bool) or not isinstance(declared_bytes, int) or declared_bytes < 0:
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "artifact_metadata_corrupt", None, None

    try:
        blob_fd = _open_acp_blob_no_follow(plane_root, sha256)
    except FileNotFoundError:
        if _acp_artifact_is_expired(connection, artifact_id):
            return _ACP_TRANSCRIPT_STATE_BODY_EXPIRED, "body_expired", None, sha256
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "blob_missing", None, sha256
    except _AcpBackendUnavailable:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
            return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "blob_not_regular_file", None, sha256
        raise _AcpBackendUnavailable("blob_store_unavailable") from None

    try:
        try:
            st = os.fstat(blob_fd)
        except OSError:
            raise _AcpBackendUnavailable("blob_store_unavailable") from None
        if not stat.S_ISREG(st.st_mode):
            return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "blob_not_regular_file", None, sha256
        if st.st_size != declared_bytes:
            return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "blob_digest_mismatch", None, sha256
        if declared_bytes > _ACP_TRANSCRIPT_MAX_BODY_BYTES:
            if _acp_artifact_is_expired(connection, artifact_id):
                return _ACP_TRANSCRIPT_STATE_BODY_EXPIRED, "body_expired", None, sha256
            return _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL, "body_too_large", None, sha256
        try:
            with os.fdopen(blob_fd, "rb") as handle:
                blob_fd = -1
                raw = handle.read(_ACP_TRANSCRIPT_MAX_BODY_BYTES + 1)
        except OSError:
            raise _AcpBackendUnavailable("blob_store_unavailable") from None
    finally:
        if blob_fd >= 0:
            os.close(blob_fd)

    if _acp_artifact_is_expired(connection, artifact_id):
        return _ACP_TRANSCRIPT_STATE_BODY_EXPIRED, "body_expired", None, sha256
    if len(raw) != declared_bytes or hashlib.sha256(raw).hexdigest() != sha256:
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "blob_digest_mismatch", None, sha256
    try:
        text = raw.decode("utf-8")
        _acp_json_bytes(text)
    except (UnicodeError, ValueError):
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "body_not_utf8", None, sha256
    try:
        redacted_text = _redact_and_sanitize_text(text)
        redacted_bytes = redacted_text.encode("utf-8")
        _acp_json_bytes(redacted_text)
    except _AcpRedactionDepthExceeded:
        return _ACP_TRANSCRIPT_STATE_WITHHELD, "redaction_depth_exceeded", None, sha256
    except (_AcpBodyEncodingError, TypeError, ValueError, UnicodeError):
        return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, "body_redaction_failed", None, sha256
    if len(redacted_bytes) > _ACP_TRANSCRIPT_MAX_BODY_BYTES:
        return _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL, "body_too_large", None, sha256
    return _ACP_TRANSCRIPT_STATE_OK, None, redacted_text, sha256


def _acp_transcript_payload(
    conversation_id: str,
    entries: list[dict[str, Any]],
    *,
    truncated: bool,
) -> dict[str, Any]:
    """Assemble one HTTP 200 ACP transcript payload with its derived top-level state."""
    transcript_state, transcript_reason = _acp_transcript_summary_state(entries, truncated=truncated)
    return {
        "conversation_id": _redact_and_sanitize_plain_text(conversation_id),
        "state": transcript_state,
        "label": _redact_and_sanitize_plain_text(_ACP_TRANSCRIPT_STATE_LABELS[transcript_state]),
        "reason": transcript_reason,
        "truncated": truncated,
        "messages": entries,
    }


def _acp_transcript_entries(
    connection: SQLiteConnection,
    plane_root: Path,
    conversation_id: str,
    participants: tuple[str, ...],
) -> tuple[list[dict[str, Any]], bool]:
    """Read a bounded, allowlisted, redacted ACP transcript with an explicit state for every turn.

    Turns: every ``comms_messages`` row of the conversation in insertion order, whether or not an
    event links it, then each event-linked message id with no row in the conversation (served as
    ``message_row_missing``); events supply the round where they link a turn.
    Row-count cap (``_ACP_TRANSCRIPT_MAX_MESSAGES``, 32): checked in SQL before joining or
    materializing message rows, with ``LIMIT`` enforced inside the ``page`` CTE.
    Producer/kind allowlist: only ``acpx-discuss:<lane>`` and ``authority-message`` artifacts
    with exact kind in ``{request, reply, synthesis}`` are served; off-list turns are withheld
    with a typed reason. Every allowed body and label passes through ``redact_text`` then
    ``sanitize_text`` before post-redaction body/response caps and serialization.
    Response-cap contract (``_ACP_TRANSCRIPT_MAX_RESPONSE_BYTES``, 512 KiB): after finalizing
    retention over all candidate turns in one snapshot, if the all-``ok`` serialized HTTP
    response exceeds the cap, reserve for every not-yet-decided surviving turn the size of its
    smaller serialized representation (``ok`` when its serialized ``ok`` entry fits within its
    ``oversized_or_partial`` entry, else ``oversized_or_partial``), then walk surviving turns
    in transcript order and admit each turn as ``ok`` if the exact serialized HTTP response
    with that choice plus the reserved minimum of all remaining turns stays within the cap;
    otherwise mark it ``oversized_or_partial`` (``reason="response_budget_exceeded"``,
    ``body=None``). No turn is dropped and the serialized response stays within the cap.
    """
    max_messages = max(0, int(_ACP_TRANSCRIPT_MAX_MESSAGES))
    connection.execute("BEGIN DEFERRED")
    try:
        # Turns are every comms_messages row of the conversation, in insertion order (rows are
        # immutable, so rowid order is persistence order), then every event-linked message id with
        # no row in this conversation, in event order, served as message_row_missing. Events add
        # the round where a turn is linked; an unlinked turn has no round.
        count_row = connection.execute(
            """
            SELECT COUNT(*) AS message_count
            FROM (
                SELECT message_id FROM comms_messages WHERE conversation_id = ?
                UNION
                SELECT message_id FROM acp_conversation_events
                WHERE conversation_id = ? AND message_id IS NOT NULL
                LIMIT ?
            )
            """,
            (conversation_id, conversation_id, max_messages + 1),
        ).fetchone()
        observed_messages = int(count_row["message_count"]) if count_row is not None else 0
        truncated = observed_messages > max_messages

        rows = (
            connection.execute(
                """
                WITH page AS (
                    SELECT message_id, orphan, position
                    FROM (
                        SELECT message_id, 0 AS orphan, rowid AS position
                        FROM comms_messages
                        WHERE conversation_id = ?
                        UNION ALL
                        SELECT message_id, 1 AS orphan, MIN(sequence) AS position
                        FROM acp_conversation_events AS orphan_events
                        WHERE conversation_id = ? AND message_id IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM comms_messages AS linked
                              WHERE linked.message_id = orphan_events.message_id
                                AND linked.conversation_id = ?
                          )
                        GROUP BY message_id
                    )
                    ORDER BY orphan ASC, position ASC
                    LIMIT ?
                )
                SELECT messages.message_id, messages.kind, messages.sender, messages.recipient,
                       CASE
                           WHEN messages.body_artifact_id IS NULL
                                AND messages.content_sha256 IS NULL
                                AND LENGTH(CAST(messages.body_inline AS BLOB)) <= ?
                           THEN messages.body_inline
                       END AS body_inline,
                       messages.body_artifact_id, messages.content_sha256,
                       messages.created_at, event_round.round, event_round.round_invalid,
                       event_round.non_synthesis_events,
                       event_round.message_id IS NOT NULL AS linked
                FROM page
                LEFT JOIN comms_messages AS messages
                       ON messages.message_id = page.message_id
                      AND messages.conversation_id = ?
                LEFT JOIN (
                    SELECT message_id,
                           CASE
                               WHEN COUNT(round) = 0 THEN NULL
                               WHEN COUNT(round) = COUNT(*)
                                    AND SUM(CASE WHEN typeof(round) != 'integer' OR round < 1 THEN 1 ELSE 0 END) = 0
                                    AND MIN(round) = MAX(round)
                               THEN MIN(round)
                           END AS round,
                           CASE
                               WHEN COUNT(round) = 0 THEN 0
                               WHEN COUNT(round) = COUNT(*)
                                    AND SUM(CASE WHEN typeof(round) != 'integer' OR round < 1 THEN 1 ELSE 0 END) = 0
                                    AND MIN(round) = MAX(round)
                               THEN 0
                               ELSE 1
                           END AS round_invalid,
                           SUM(
                               CASE
                                   WHEN typeof(event_type) = 'text'
                                        AND LOWER(REPLACE(TRIM(event_type), '-', '_'))
                                            IN ('synthesis', 'synthesis_complete', 'synthesis_terminal')
                                   THEN 0
                                   ELSE 1
                               END
                           ) AS non_synthesis_events
                    FROM acp_conversation_events
                    WHERE conversation_id = ? AND message_id IN (SELECT message_id FROM page)
                    GROUP BY message_id
                ) AS event_round
                       ON event_round.message_id = page.message_id
                ORDER BY page.orphan ASC, page.position ASC
                """,
                (
                    conversation_id,
                    conversation_id,
                    conversation_id,
                    max_messages,
                    _ACP_TRANSCRIPT_MAX_BODY_BYTES,
                    conversation_id,
                    conversation_id,
                ),
            ).fetchall()
            if max_messages > 0
            else []
        )
    finally:
        connection.rollback()

    allowed_lanes = frozenset({"root", "codex", *participants})
    allowed_producers = _acp_allowed_producers(allowed_lanes)

    entries: list[dict[str, Any]] = []
    candidates: list[tuple[int, str, str | None, str | None]] = []

    for index, row in enumerate(rows, start=1):
        round_invalid = bool(row["round_invalid"])
        non_synthesis_events = int(row["non_synthesis_events"] or 0)
        round_number = None if round_invalid else _acp_int(row["round"], minimum=1)
        if not round_invalid and row["round"] is not None and round_number is None:
            round_invalid = True
        artifact_id: str | None = None
        digest_lower: str | None = None
        if row["message_id"] is None:
            kind = sender = recipient = created_at = None
            state = _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT
            reason: str | None = "message_row_missing"
            body: str | None = None
        else:
            raw_kind = row["kind"]
            kind_malformed = not isinstance(raw_kind, str) or not raw_kind
            kind_off_allowlist = not kind_malformed and raw_kind not in _ACP_TRANSCRIPT_KINDS
            kind = None if (kind_malformed or kind_off_allowlist) else _redact_and_sanitize_plain_text(raw_kind)

            raw_sender = row["sender"]
            sender = (
                _redact_and_sanitize_plain_text(raw_sender)
                if isinstance(raw_sender, str) and raw_sender in allowed_lanes
                else None
            )
            raw_recipient = row["recipient"]
            recipient = (
                _redact_and_sanitize_plain_text(raw_recipient)
                if isinstance(raw_recipient, str) and raw_recipient in allowed_lanes
                else None
            )
            created_at = _acp_timestamp(row["created_at"])
            if (
                row["linked"]
                and round_number is None
                and not kind_off_allowlist
                and (non_synthesis_events > 0 or kind != "synthesis")
            ):
                round_invalid = True
            if round_invalid or kind_malformed or None in (sender, recipient, created_at):
                state = _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT
                reason = "malformed_turn_metadata"
                body = None
            elif kind_off_allowlist:
                state = _ACP_TRANSCRIPT_STATE_WITHHELD
                reason = "kind_not_allowlisted"
                body = None
            else:
                raw_artifact_id = row["body_artifact_id"]
                artifact_ref_error: str | None = None
                if raw_artifact_id is not None:
                    if isinstance(raw_artifact_id, str) and raw_artifact_id.strip():
                        artifact_id = raw_artifact_id
                    else:
                        artifact_ref_error = "malformed_artifact_reference"
                else:
                    linked = connection.execute(
                        """SELECT artifact_id FROM message_artifacts
                           WHERE message_id = ? AND relation = 'body'
                           ORDER BY artifact_id ASC LIMIT 2""",
                        (row["message_id"],),
                    ).fetchall()
                    if len(linked) == 1:
                        linked_id = linked[0]["artifact_id"]
                        if isinstance(linked_id, str) and linked_id.strip():
                            artifact_id = linked_id
                        else:
                            artifact_ref_error = "malformed_artifact_reference"
                    elif len(linked) > 1:
                        artifact_ref_error = "malformed_artifact_reference"

                raw_digest = row["content_sha256"]
                if isinstance(raw_digest, str) and _ACP_SHA256_RE.fullmatch(raw_digest.lower()):
                    digest_lower = raw_digest.lower()

                if artifact_ref_error is not None:
                    state = _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT
                    reason = artifact_ref_error
                    body = None
                elif artifact_id is not None:
                    state, reason, body, artifact_sha256 = _read_acp_artifact_body(
                        connection,
                        plane_root,
                        artifact_id,
                        content_sha256=row["content_sha256"],
                        allowed_producers=allowed_producers,
                    )
                    if artifact_sha256 is not None:
                        digest_lower = artifact_sha256
                else:
                    # Inline-only rows without an artifact have no verified producer: detect
                    # expired shared digests first, otherwise withhold with a typed reason.
                    if digest_lower is None:
                        digest_lower = _acp_inline_body_digest(row["body_inline"])
                    if digest_lower is not None and _acp_digest_is_expired(connection, digest_lower):
                        state = _ACP_TRANSCRIPT_STATE_BODY_EXPIRED
                        reason = "body_expired"
                        body = None
                    else:
                        state = _ACP_TRANSCRIPT_STATE_WITHHELD
                        reason = "producer_not_allowlisted"
                        body = None

        entry: dict[str, Any] = {
            "ordinal": index,
            "state": state,
            "label": _redact_and_sanitize_plain_text(_ACP_TRANSCRIPT_STATE_LABELS[state]),
            "reason": reason,
            "kind": kind,
            "sender": sender,
            "recipient": recipient,
            "created_at": created_at,
            "body": body,
        }
        if round_number is not None:
            entry["round"] = round_number
        entries.append(entry)
        if state == _ACP_TRANSCRIPT_STATE_OK and body is not None:
            candidates.append((len(entries) - 1, body, artifact_id, digest_lower))

    # Recheck retention for ALL candidate turns in ONE single SQLite SELECT snapshot after the
    # last blob read finishes, BEFORE response budgeting.
    surviving: list[tuple[int, str]] = []
    if candidates:
        art_ids = sorted({art_id for _, _, art_id, _ in candidates if art_id is not None})
        digests = sorted({digest for _, _, _, digest in candidates if digest is not None})
        expired_art_ids: set[str] = set()
        expired_digests: set[str] = set()
        where_parts: list[str] = []
        params: list[str] = []
        if art_ids:
            where_parts.append(f"artifact_id IN ({','.join('?' for _ in art_ids)})")
            params.extend(art_ids)
        if digests:
            where_parts.append(f"LOWER(sha256) IN ({','.join('?' for _ in digests)})")
            params.extend(digests)
        if where_parts:
            for art_row in connection.execute(
                f"SELECT artifact_id, sha256, retention_class FROM artifacts WHERE {' OR '.join(where_parts)}",
                params,
            ).fetchall():
                klass = art_row["retention_class"]
                if isinstance(klass, str) and klass.startswith(RETENTION_EXPIRED_PREFIX):
                    expired_art_ids.add(str(art_row["artifact_id"]))
                    raw_sha = art_row["sha256"]
                    if isinstance(raw_sha, str):
                        expired_digests.add(raw_sha.lower())
        for entry_idx, text, art_id, digest_lower in candidates:
            if (art_id is not None and art_id in expired_art_ids) or (
                digest_lower is not None and digest_lower in expired_digests
            ):
                entries[entry_idx]["state"] = _ACP_TRANSCRIPT_STATE_BODY_EXPIRED
                entries[entry_idx]["label"] = _redact_and_sanitize_plain_text(
                    _ACP_TRANSCRIPT_STATE_LABELS[_ACP_TRANSCRIPT_STATE_BODY_EXPIRED]
                )
                entries[entry_idx]["reason"] = "body_expired"
                entries[entry_idx]["body"] = None
            else:
                surviving.append((entry_idx, text))

    # Budget surviving turns per the response-cap contract: reserve each undecided turn's smaller
    # serialized representation (ok when ok <= oversized_or_partial, else oversized_or_partial),
    # then walk in transcript order admitting ok whenever the exact serialized payload fits <= cap.
    if surviving and len(
        _acp_json_bytes(_acp_transcript_payload(conversation_id, entries, truncated=truncated))
    ) > _ACP_TRANSCRIPT_MAX_RESPONSE_BYTES:
        oversized_label = _redact_and_sanitize_plain_text(
            _ACP_TRANSCRIPT_STATE_LABELS[_ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL]
        )
        ok_label = _redact_and_sanitize_plain_text(_ACP_TRANSCRIPT_STATE_LABELS[_ACP_TRANSCRIPT_STATE_OK])
        for entry_idx, text in surviving:
            entry = entries[entry_idx]
            ok_size = len(_acp_json_bytes(entry))
            entry["state"] = _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL
            entry["label"] = oversized_label
            entry["reason"] = "response_budget_exceeded"
            entry["body"] = None
            if ok_size <= len(_acp_json_bytes(entry)):
                entry["state"] = _ACP_TRANSCRIPT_STATE_OK
                entry["label"] = ok_label
                entry["reason"] = None
                entry["body"] = text
        for entry_idx, text in surviving:
            entry = entries[entry_idx]
            if entry["state"] == _ACP_TRANSCRIPT_STATE_OK:
                continue
            entry["state"] = _ACP_TRANSCRIPT_STATE_OK
            entry["label"] = ok_label
            entry["reason"] = None
            entry["body"] = text
            if (
                len(_acp_json_bytes(_acp_transcript_payload(conversation_id, entries, truncated=truncated)))
                > _ACP_TRANSCRIPT_MAX_RESPONSE_BYTES
            ):
                entry["state"] = _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL
                entry["label"] = oversized_label
                entry["reason"] = "response_budget_exceeded"
                entry["body"] = None

    return entries, truncated


def _acp_transcript_summary_state(
    entries: list[dict[str, Any]],
    *,
    truncated: bool,
) -> tuple[str, str | None]:
    """Derive the transcript-level state and typed reason from its turns and truncation flag."""
    for entry in entries:
        if entry["state"] == _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT:
            return _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT, cast(str, entry["reason"])
    if truncated:
        return _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL, "message_limit_exceeded"
    for entry in entries:
        if entry["state"] == _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL:
            return _ACP_TRANSCRIPT_STATE_OVERSIZED_OR_PARTIAL, cast(str, entry["reason"])
    for entry in entries:
        if entry["state"] == _ACP_TRANSCRIPT_STATE_WITHHELD:
            return _ACP_TRANSCRIPT_STATE_WITHHELD, cast(str, entry["reason"])
    for entry in entries:
        if entry["state"] == _ACP_TRANSCRIPT_STATE_BODY_EXPIRED:
            return _ACP_TRANSCRIPT_STATE_BODY_EXPIRED, "body_expired"
    return _ACP_TRANSCRIPT_STATE_OK, None


def _acp_backend_unavailable_response(conversation_id: str | None, reason: str) -> tuple[int, dict[str, Any]]:
    return (
        503,
        {
            "conversation_id": _redact_and_sanitize_plain_text(conversation_id) if conversation_id is not None else None,
            "state": _ACP_TRANSCRIPT_STATE_BACKEND_UNAVAILABLE,
            "label": _redact_and_sanitize_plain_text(
                _ACP_TRANSCRIPT_STATE_LABELS[_ACP_TRANSCRIPT_STATE_BACKEND_UNAVAILABLE]
            ),
            "reason": reason,
            "detail": "ACP transcript store unavailable",
        },
    )


def get_acp_conversation_transcript(
    conversation_id: str, *, ctx: MonitorContext
) -> tuple[int, dict[str, Any]]:
    """Return ``(http_status, payload)`` for one bounded ACP transcript with explicit typed states."""
    safe_id = _acp_identifier(conversation_id)
    try:
        plane_root, connection = _open_acp_transcript_store(ctx)
    except _AcpBackendUnavailable as exc:
        return _acp_backend_unavailable_response(safe_id, exc.reason)
    try:
        if safe_id is None:
            # 404 is reserved for a valid id that a completed lookup did not find.
            return 400, {"detail": "Invalid conversation id", "reason": "invalid_conversation_id"}
        conversation = connection.execute(
            "SELECT participants_json FROM acp_conversations WHERE conversation_id = ?", (safe_id,)
        ).fetchone()
        if conversation is None:
            return 404, {"detail": "Conversation not found", "reason": "conversation_not_found"}
        participants, participant_error = _acp_transcript_participants(conversation["participants_json"])
        if participants is None:
            return (
                200,
                {
                    "conversation_id": _redact_and_sanitize_plain_text(safe_id),
                    "state": _ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT,
                    "label": _redact_and_sanitize_plain_text(
                        _ACP_TRANSCRIPT_STATE_LABELS[_ACP_TRANSCRIPT_STATE_MISSING_OR_CORRUPT]
                    ),
                    "reason": participant_error or "malformed_participants",
                    "truncated": False,
                    "messages": [],
                },
            )
        entries, truncated = _acp_transcript_entries(connection, plane_root, safe_id, participants)
    except _AcpBackendUnavailable as exc:
        return _acp_backend_unavailable_response(safe_id, exc.reason)
    except sqlite3.Error as exc:
        return _acp_backend_unavailable_response(
            safe_id, "store_busy" if _is_sqlite_busy_error(exc) else "store_query_failed"
        )
    finally:
        connection.close()

    return 200, _acp_transcript_payload(safe_id, entries, truncated=truncated)


@router.get("/agents")
async def runtime_agents(ctx: MonitorContext = Depends(get_ctx)):
    unreadable: dict[str, int] = {"files": 0, "lines": 0, "records": 0}
    agents = await asyncio.to_thread(list_runtime_agents, ctx, unreadable)
    return {"agents": agents, "unreadable": _unreadable_summary(unreadable)}


@router.get("/acp/conversations")
@swr_route("runtime-acp-conversations", ACP_CONVERSATIONS_TTL_S, vary=("limit",))
def runtime_acp_conversations(
    limit: int = Query(50, ge=1, le=100),
    ctx: MonitorContext = Depends(get_ctx),
):
    """Read only, allowlisted summaries of persisted ACP conversations, with their true age."""
    return list_acp_conversations(limit=limit, ctx=ctx)


@router.get("/acp/conversations/{conversation_id}")
async def runtime_acp_conversation(
    conversation_id: str,
    ctx: MonitorContext = Depends(get_ctx),
):
    """Read one allowlisted ACP conversation timeline without message content."""
    conversation = await asyncio.to_thread(get_acp_conversation, conversation_id, ctx=ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


@router.get("/acp/conversations/{conversation_id}/transcript")
async def runtime_acp_conversation_transcript(
    conversation_id: str,
    request: Request,
    ctx: MonitorContext = Depends(get_ctx),
):
    """Read ACP transcript content for the local UI with explicit states; never mutate storage."""
    no_store = {"Cache-Control": "no-store"}
    refusal_response = local_body_read_refusal_response(request)
    if refusal_response is not None:
        return refusal_response
    if not _try_acquire_acp_transcript_slot():
        status_code, payload = _acp_backend_unavailable_response(
            _acp_identifier(conversation_id), "concurrency_limit_exceeded"
        )
        return JSONResponse(
            status_code=status_code,
            content=payload,
            headers={**no_store, "Retry-After": "1"},
        )
    try:
        status_code, payload = await asyncio.to_thread(
            get_acp_conversation_transcript, conversation_id, ctx=ctx
        )
    finally:
        _release_acp_transcript_slot()
    return JSONResponse(status_code=status_code, content=payload, headers=no_store)


@router.get("/routing")
async def runtime_routing(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """How work was routed: the last day's dispatch and review decisions, with per-lane counts.

    ``recent`` is one scan of the task records, served stale-while-revalidate.
    Store readability is probed on every request, and a listing fault makes
    ``recent`` unknown at once even when a scan is cached. While a newer scan
    runs, a stored good reading within ``ROUTING_STALE_AFTER_S`` (90 s) stays
    served with its true age; past that bound, or before any reading exists,
    ``recent`` answers ``pending`` while the scan runs on. A result that is not
    a reading (unknown or pending) carries no counts, and its ``as_of`` is the
    time of the last stored reading (None when there is none). A reading's
    ``age_s`` and ``X-Snapshot-Age-S`` count from the scan's own ``as_of``.
    Rows carry task references, catalog models, pool labels and fixed words
    only: no paths, prompts or credentials.
    """
    tasks_dir = delegate_api._tasks_dir(ctx)
    key = f"runtime-routing-decisions{ctx_cache_scope(ctx)}"

    store_ok = False

    async def read() -> tuple[dict[str, Any], bool]:
        nonlocal store_ok
        store_fault = await asyncio.to_thread(_routing_store_fault, tasks_dir)
        if store_fault is not None:
            return {"status": "unknown", "reason": store_fault}, False
        store_ok = True
        value, _, stored = await cache_read_swr(
            key, ROUTING_TTL_S, functools.partial(routing_decisions, ctx),
            storable=lambda value: (
                isinstance(value, Mapping)
                and isinstance(value.get("status"), str)
                and value.get("status") in {"ok", "partial"}
            ),
        )
        return value, stored

    task = asyncio.ensure_future(read())
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    try:
        decisions, stored = await asyncio.wait_for(asyncio.shield(task), ROUTING_WAIT_S)
    except TimeoutError:
        last = cache_get_stored(key) if store_ok else None
        last_val = last[0] if last is not None and isinstance(last[0], dict) else None
        last_scanned = _routing_started(last_val.get("as_of")) if last_val is not None else None
        last_status = last_val.get("status") if last_val is not None else None
        if (
            last_val is not None
            and isinstance(last_status, str)
            and last_status in {"ok", "partial"}
            and last_scanned is not None
            and (datetime.now(UTC) - last_scanned).total_seconds() <= ROUTING_STALE_AFTER_S
        ):
            decisions, stored = last_val, True
        else:
            decisions, stored = {"status": "pending", "reason": "task_records_being_read"}, False
    if not stored:
        # Not a reading: "unknown since" the last stored reading, never since this attempt.
        last = cache_get_stored(key)
        last_as_of = last[0].get("as_of") if last is not None and isinstance(last[0], dict) else None
        decisions = {"status": decisions.get("status"), "reason": decisions.get("reason"), "as_of": last_as_of}
    scanned = _routing_started(decisions.get("as_of")) if stored else None
    # The scan's age counts from when it read the store, not from when its result was cached.
    # Millisecond display, the same quantum ``X-Snapshot-Age-S`` prints. ``as_of`` is
    # ``isoformat`` (microseconds kept). Nearest rounding is at most 0.0005 s above that elapsed time.
    age = round(max((datetime.now(UTC) - scanned).total_seconds(), 0.0), 3) if scanned is not None else None
    payload = {
        "pools": [{"pool": meter, "label": label} for meter, label in routing_pools()],
        "recent": {**decisions, "age_s": age},
    }
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        age, ROUTING_STALE_AFTER_S, unavailable=age is None,
    ))


@router.get("/transport-health")
async def runtime_transport_health():
    """Return the cached Codex fresh-process probe; never launch a model.

    No ``MonitorContext`` root applies here: the receipt path and the
    product's Codex config are resolved through ``codex_transport_health``'s
    own resolvers at call time (the config through ``product_root``,
    C-4746; never re-exported as a local ``Path`` global), and the response
    is fully sanitized status fields with no filesystem paths.
    """
    return await asyncio.to_thread(
        lambda: codex_transport_health.current_transport_health(
            config_path=codex_transport_health.default_config_path(),
        ),
    )


# These HTTP views deliberately do not publish provider-authored prose. The
# scheduler/CLI readers retain their private diagnostics for local operators.
_SUBSCRIPTION_REASONS = frozenset({
    "not_configured", "unreadable", "invalid", "not_in_plan_facts", "no_reading",
    "not_reported", "no_weekly_window", "balance_not_read", "no_monitor_reading",
    "unreadable_reading", "read_time_in_future", "usage_cache_missing",
    "usage_cache_invalid", "usage_cache_unreadable", "usage_cache_not_configured",
    "provider_error", subscriptions.GROK_USAGE_HTTP_503, "expired", "not_probed", "too_early_in_window",
})
_LOGIN_REASON_CODES = CLAUDE_ACCOUNT_REFUSAL_CODES | AGY_LOGIN_CODES | {
    code.replace("claude_account", "codex_account") for code in CLAUDE_ACCOUNT_REFUSAL_CODES
} | {
    "probe_failed", "probe_timeout", "unreadable_status", "claude_cli_not_found",
    "agy_cli_not_found", "grok_cli_not_found", "grok_not_logged_in", "grok_unbound", "reading_too_old",
    account_logins.GROK_NOT_CHECKED,
    "codex_account_binding_invalid", "codex_account_unbound", "codex_account_login_unverified",
    "codex_account_not_logged_in", "codex_account_home_not_private", "codex_account_binding_shared",
    "codex_account_home_unavailable",
    "codex_account_login_expired", "codex_account_login_rejected", "codex_account_login_unreadable",
    "codex_account_renewal_failed", "codex_account_renewal_unknown", "codex_account_renewal_refused",
    "codex_account_renewal_late", "codex_account_server_silent",
}
_WINDOW_LABELS = frozenset({
    "Weekly", "Session", "Primary", "Secondary", "Tertiary", "primary", "secondary", "tertiary",
    "Code review", "Gemini weekly", "Gemini 5-hour", "Claude/GPT weekly", "Claude/GPT 5-hour",
    "Claude", "Codex", "Grok", "Cursor", "Gemini", "Claude/GPT", "Auto", "API", "Total",
})


def _subscription_section(raw: object) -> dict[str, Any]:
    row = panel_values.mapping(raw)
    out = panel_values.scalars(
        row,
        numbers=("age_s", "window_minutes", "used_pct", "left_pct", "resets_in_s", "headroom_pct",
                 "expected_used_pct", "runs_out_in_s", "balance", "count", "days_to_end", "days_to_renewal"),
        flags=("reset_passed", "lasts_to_reset", "expired", "cancelled", "ended"),
        times=("read_at", "resets_at", "runs_out_at", "renews_on", "ends_on", "next_renewal_on", "expires_on"),
    )
    for key, allowed in {
        "status": {"ok", "none", "unknown", "fresh", "stale", "missing", "invalid", "unreadable", "not_configured"},
        "state": {"on_pace", "deficit", "reserve"},
        "source": {"provider", "computed", "plan_facts", "usage_cache", "monitor"},
        "label": _WINDOW_LABELS,
        "unit": {"credits", "USD"},
        "kind": {"weekly reset", "session reset", "weekly", "session", "reset", "5-hour"},
    }.items():
        if key in row:
            out[key] = panel_values.choice(row[key], allowed)
    if "reason" in row:
        out["reason_code"] = panel_values.reason(row.get("reason"), _SUBSCRIPTION_REASONS)
    if "items" in row:
        out["items"] = [_subscription_section(item) for item in panel_values.rows(row["items"], 10)]
    # name, summary and reset_description are arbitrary provider or plan-facts text.
    return out


def _public_subscriptions(raw: object, *, routing_pools: Mapping[str, Any] | None = None) -> dict[str, Any]:
    snapshot = panel_values.mapping(raw)
    now = subscriptions._moment(snapshot.get("generated_at")) or datetime.now(UTC)
    if routing_pools is None:
        routing_pools = subscriptions.pool_statuses(snapshot, now=now, config=subscriptions.pace_config_or_none(),
                                                    readings=subscriptions.READINGS)
    providers = []
    identities = {provider: (label, {account: key for account, key, *_ in accounts})
                  for provider, label, accounts in subscriptions.PROVIDERS}
    closed = subscriptions.closed_pools()
    for provider in panel_values.rows(snapshot.get("providers"), 16):
        provider_id = provider.get("provider")
        identity = identities.get(provider_id) if isinstance(provider_id, str) else None
        if identity is None:
            continue
        label, accounts = identity
        rows = []
        for account in panel_values.rows(provider.get("accounts"), 16):
            name = panel_values.choice(account.get("account"), accounts)
            if name is None or subscriptions.POOL_IDS[name] in closed:
                continue
            row: dict[str, Any] = {"account": name, "plan_key": accounts[name],
                   "watch_only": subscriptions.is_watch_only(name),
                   "source": panel_values.choice(account.get("source"), {"usage_cache", "monitor"})}
            for section in ("reading", "weekly", "session", "pace", "credits", "banked_resets", "plan"):
                row[section] = _subscription_section(account.get(section))
            pool = panel_values.mapping(routing_pools.get(subscriptions.POOL_IDS[name]))
            row["unspent_headroom"] = subscriptions.public_forecast(pool.get("unspent_headroom"))
            row["extra_windows"] = [_subscription_section(window)
                                    for window in panel_values.rows(account.get("extra_windows"), 20)]
            # Percent breakdown labels have their own closed vocabulary in the reader.
            row["breakdown"] = [
                {"label": item["label"], "value": item["value"]}
                for item in panel_values.rows(account.get("breakdown"), 10)
                if panel_values.choice(item.get("label"), {"Cursor", "Grok", "Gemini", "Claude/GPT"})
                and isinstance(item.get("value"), str)
                and re.fullmatch(r"(?:100|[0-9]{1,2})(?:\.[0-9]{1,2})?%", item["value"])
            ]
            rows.append(row)
        if rows:
            providers.append({"provider": provider["provider"], "label": label, "accounts": rows})
    sources = panel_values.mapping(snapshot.get("sources"))
    try:
        catalog_model_ids = current_catalog_model_ids(load_model_catalog())
    except (OSError, ValueError):
        catalog_model_ids = None
    return {**panel_values.scalars(snapshot, numbers=("stale_after_s",), times=("generated_at",)),
            "sources": {key: _subscription_section(sources.get(key)) for key in ("usage_cache", "plan_facts")},
            "catalog_models": sorted(catalog_model_ids) if catalog_model_ids is not None else None,
            "providers": providers}


def _public_logins(raw: object, ends: object) -> dict[str, Any]:
    snapshot = panel_values.mapping(raw)
    rows: dict[str, list[dict[str, Any]]] = {"accounts": [], "servers": []}
    names = {"Claude a": "claude", "Claude b": "claude", "Codex a": "codex", "Codex b": "codex",
             "AGY": "agy", "AGY b": "agy", "Grok": "grok"}
    for kind, limit in (("accounts", 8), ("servers", 32)):
        for row in panel_values.rows(snapshot.get(kind), limit):
            name, server = panel_values.choice(row.get("account"), names), str(row.get("server"))
            if name is None:
                continue
            shown = {"server": server if opaque_host_id(server) else "another server"} if kind == "servers" else {}
            mail_error = panel_values.choice(row.get("owner_email_error"), account_logins.OWNER_EMAIL_ERRORS)
            if mail_error:
                shown["owner_email_error"] = mail_error
            if name == "Grok":
                app = panel_values.choice(row.get("app"), {"Grok Build"})
                if app:
                    shown["app"] = app
                raw_version = row.get("version")
                if isinstance(raw_version, str) and (
                    raw_version == "unknown" or re.fullmatch(r"2\.[0-9]{1,4}\.[0-9]{1,4}", raw_version)
                ):
                    shown["version"] = raw_version
                auth_provider = panel_values.choice(row.get("auth_provider"), {"cursor"})
                if auth_provider:
                    shown["auth_provider"] = auth_provider
            rows[kind].append({
                "account": name, "provider": names[name], **shown,
                **panel_values.scalars(row, flags=("logged_in", "expiry_reported"), times=("expires_at",)),
                "reason_code": panel_values.reason(row.get("error"), _LOGIN_REASON_CODES)})
    subscriptions_ends = panel_values.mapping(ends)
    return {"state": panel_values.choice(snapshot.get("state"), {"pending", "ok"}, "unknown"),
            **panel_values.scalars(snapshot, times=("read_at", "servers_read_at")), **rows,
            "subscriptions": {"ends": {key: panel_values.scalars(panel_values.mapping(value),
                                                                          flags=("ended",), times=("ends_on",))
                                        for key, value in panel_values.mapping(subscriptions_ends.get("ends")).items()
                                        if key in {"claude_a", "claude_b", "codex_a", "codex_b", "agy", "grok"}},
                              "reason_code": panel_values.reason(subscriptions_ends.get("reason"),
                                                                 {"not_configured", "unreadable", "invalid"})}}


@router.get("/logins")
def runtime_logins():
    """Sign-in health of the subscription accounts and the cancelled subscriptions' end dates.

    ``accounts`` comes from a background snapshot (``account_logins``): signed in
    or not, and the sign-in end date where the CLI reports one. No email, organization, directory or credential. ``state`` is
    ``pending`` until the first snapshot exists. ``subscriptions`` holds the
    operator's end dates for cancelled subscriptions, read from the host config.
    """
    payload = _public_logins(account_logins.logins_snapshot(), account_logins.subscription_ends())
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        # 600 s between refreshes, the probe window, two page cycles and
        # collection margin. This is display freshness, never login admission.
        panel_values.observation_age_s(payload.get("read_at")), account_logins.TTL_S + 300.0,
        unavailable=payload.get("state") != "ok",
    ))


@router.get("/subscriptions")
def runtime_subscriptions():
    """Every subscription account's usage, pace, windows, credits, banked resets and plan facts.

    One row per account, grouped by provider (``providers[].accounts[]``), for
    the home page and for dispatch planning. Built by
    ``subscriptions.subscriptions_snapshot`` from the host's usage cache, the
    Monitor's Claude readings and the operator's plan-facts file; it
    never calls a provider. ``catalog_models`` lists the fleet catalog's
    non-retired model IDs, or is ``null`` if the catalog cannot be read.
    A missing usage value is ``null`` in a section
    whose ``status`` is ``unknown`` with a ``reason_code``; a reading older than
    15 minutes is ``stale``. The heading is ``unavailable`` only when no
    non-ended account has a fresh or stale reading. Fresh readings beside an
    unknown or stale one stay visible as ``stale``, at the age of the readings
    that exist. Provider prose and plan names are omitted from HTTP; the local
    console reader retains its private diagnostic view.
    """
    payload = _public_subscriptions(subscriptions.subscriptions_snapshot())
    readings = [
        panel_values.mapping(account.get("reading"))
        for provider in payload["providers"]
        for account in provider["accounts"]
        if not panel_values.mapping(account.get("plan")).get("ended") and not account["watch_only"]
    ]
    # A fresh or stale row is a reading the panel can show. Unknown is a gap in
    # that row, not an empty panel, so it must not discard the other ages.
    usable = [
        reading for reading in readings
        if isinstance(reading.get("status"), str) and reading.get("status") in {"fresh", "stale"}
    ]
    ages = [reading["age_s"] for reading in usable if panel_values.number(reading.get("age_s")) is not None]
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        max(ages) if ages else None, payload.get("stale_after_s", subscriptions.STALE_AFTER_S),
        unavailable=not usable,
        stale=bool(usable) and any(reading.get("status") != "fresh" for reading in readings),
    ))
