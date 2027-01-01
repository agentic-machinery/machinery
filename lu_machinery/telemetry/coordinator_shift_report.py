"""Daily coordinator shift token and output report for the process report (#2954).

Reads authoritative coordinator shift records (``"orchestrator"`` in task record) from the task store
(``<batch_state>/tasks`` and ``archive/``) for one UTC calendar day, normalizes provider-specific token and
cache counters across the three deployed harnesses (Codex, Claude, AGY) without double counting inclusive
counters, excludes ordinary child workers from coordinator totals, and reports per-shift and
per-coordinator-family (Sol, Opus, Neon) output metrics alongside token spend, CPU time and peak memory.

Missing or unavailable sources and counters are reported as ``None`` (unknown), never zero. Public callers
and server-filtered runs receive a withheld stub without reading task records or Fleet Comms.
"""

from __future__ import annotations

import errno
import itertools
import math
import os
import re
import sqlite3
import stat
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.api import model_stats_rows
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import collector_task_batch, read_monitor_task
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.dispatcher.store import TERMINAL
from lu_machinery.fleet_comms.artifacts import ArtifactStore, ArtifactStoreError
from lu_machinery.model_families import Family, normalize_family
from lu_machinery.orchestration.dispatch_admission import (
    ORCHESTRATOR_KEY,
    WRITE_CAPABLE_MODES,
    orchestrator_stream,
)
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.orchestration.task_record_store import (
    ARCHIVE_DIR_NAME,
    iter_task_records,
    parse_task_record,
    read_task_record_bytes,
)
from lu_machinery.telemetry import emit

REPORT_SCHEMA = "coordinator-shift-report.v1"
COORDINATOR_FAMILIES: tuple[str, ...] = ("sol", "opus", "neon")
RECEIPT_STATES: tuple[str, ...] = ("final", "current", "failed", "unreported", "ambiguous")

_ACTIVE_STATUSES = frozenset({"spawning", "running"})
_FAILED_TERMINAL_STATUSES = frozenset({"failed", "timeout", "rate_limited", "cancelled", "crashed"})
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_RUN_NONCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SHA40_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_PR_REF_RE = re.compile(r"^(?:([A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+))?#([1-9][0-9]*)\Z")
_DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_REPORT_FIELDS = frozenset({"landed", "moving", "stuck", "need"})
_EMPTY_MARKERS = frozenset({"", "none", "none reported", "nothing", "n/a", "na", "-"})
_MAX_USAGE_COUNT = 2**63 - 1
_MAX_REPORT_BYTES = 4096
_DEFAULT_SILENCE_MINUTES = 60
_MAX_PARENT_DEPTH = 8
_SUPPORTED_HARNESSES = frozenset({"codex", "claude", "agy"})


@dataclass(frozen=True)
class ExpectedStream:
    """One expected coordinator stream from ``coordinator_reporting.yaml``."""

    stream: str
    name: str
    silence_minutes: int = _DEFAULT_SILENCE_MINUTES


@dataclass(frozen=True)
class CoordinatorReportMessage:
    """One parsed ``coordinator-report.v1`` status message emitted by a shift."""

    created_at: datetime
    landed: tuple[str, ...]
    stuck: tuple[str, ...]


@dataclass(frozen=True)
class NormalizedUsage:
    """Normalized token counters for one shift, keeping known zero distinct from absent."""

    input_tokens: int | None
    uncached_input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    cache_attribution: str  # "known" | "known_zero" | "absent" | "invalid"
    usage_status: str  # "complete" | "partial" | "missing" | "invalid"
    usage_unknown_reason: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "uncached_input_tokens": self.uncached_input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "cache_attribution": self.cache_attribution,
            "usage_status": self.usage_status,
            "usage_unknown_reason": self.usage_unknown_reason,
        }


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _parse_utc(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp with an explicit offset into UTC; reject naive timestamps."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def resolve_report_day(until: datetime, report_day: date | str | None = None) -> date:
    """Resolve the UTC calendar day for the shift report.

    Defaults to the latest completed UTC calendar day strictly ending at or before ``until``
    (so the 06:00 UTC daily timer and any same-day replay evaluate the same 24-hour UTC day).
    """
    if report_day is None:
        return until.astimezone(UTC).date() - timedelta(days=1)
    if isinstance(report_day, datetime):
        raise ValueError("report_day must be a YYYY-MM-DD calendar date")
    if isinstance(report_day, date):
        return report_day
    if not isinstance(report_day, str) or not _DAY_RE.fullmatch(report_day):
        raise ValueError("report_day must match YYYY-MM-DD")
    try:
        return date.fromisoformat(report_day)
    except ValueError as exc:
        raise ValueError(f"invalid report_day: {report_day}") from exc


def day_window(report_day: date) -> tuple[datetime, datetime]:
    """Return the half-open UTC interval ``[00:00:00Z, next_day 00:00:00Z)``."""
    start = datetime(report_day.year, report_day.month, report_day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


def delivery_idempotency_key(report_day: date) -> str:
    return f"coordinator-shift-report-{report_day.isoformat()}"


def withheld(reason: str, *, report_day: date) -> dict[str, Any]:
    """Return a public-safe withheld stub without reading private task records or Fleet Comms."""
    start, end = day_window(report_day)
    return {
        "schema_version": REPORT_SCHEMA,
        "withheld": True,
        "available": False,
        "reason": reason,
        "report_day": report_day.isoformat(),
        "window": {"since": _iso(start), "until": _iso(end)},
        "delivery_idempotency_key": delivery_idempotency_key(report_day),
        "denominator": None,
        "sources": {},
        "totals": None,
        "by_coordinator_family": {},
        "shifts": [],
    }


def _valid_count(value: object) -> int | None:
    if type(value) is int and 0 <= value <= _MAX_USAGE_COUNT:
        return value
    return None


def _invalid_present(mapping: Mapping[str, Any], key: str) -> bool:
    return key in mapping and mapping[key] is not None and _valid_count(mapping[key]) is None


def _shift_resources(record: Mapping[str, Any]) -> dict[str, int | None]:
    """CPU time and peak memory the shift's own record carries; an absent or invalid value is ``None``.

    Settlement writes ``worker_memory_peak_bytes`` for local and placed runs alike. No recorder writes
    ``worker_cpu_usage_usec`` (cgroup ``cpu.stat`` ``usage_usec``) yet, so CPU time stays unknown until one does.
    """
    return {
        "cpu_time_usec": _valid_count(record.get("worker_cpu_usage_usec")),
        "peak_memory_bytes": _valid_count(record.get("worker_memory_peak_bytes")),
    }


def _detect_usage_harness(usage: Mapping[str, Any], harness: str | None) -> str | None:
    """Identify which provider counter convention ``usage`` uses without guessing."""
    if "cached_input_tokens" in usage:
        return "codex"
    if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage or "claude_usage_unknown_reason" in usage:
        return "claude"
    if "cache_read_tokens" in usage or "thinking_tokens" in usage:
        return "agy"
    normalized = harness.strip().lower() if isinstance(harness, str) else ""
    if normalized in _SUPPORTED_HARNESSES:
        return normalized
    return None


def normalize_usage(usage: object, *, harness: str | None = None) -> NormalizedUsage:
    """Normalize provider-specific token and cache counters without double counting inclusive fields.

    Provider conventions (matching ``lu_machinery.api.model_stats_rows.tokens``):
    - Codex: ``input_tokens`` is inclusive of ``cached_input_tokens``; ``output_tokens`` is inclusive
      of ``reasoning_output_tokens``.
    - Claude: ``input_tokens`` is exclusive of ``cache_creation_input_tokens`` and
      ``cache_read_input_tokens``; uncached input = ``input_tokens + cache_creation_input_tokens``;
      total input = ``uncached_input + cache_read_input_tokens``.
    - Grok: one row of counters per model, in camel case, with the meaning of Claude's.
    - AGY: ``input_tokens`` is exclusive of ``cache_read_tokens``; total input =
      ``input_tokens + cache_read_tokens``; output = ``output_tokens + thinking_tokens``.
    """
    if not isinstance(usage, Mapping) or not usage:
        return NormalizedUsage(None, None, None, None, None, "absent", "missing", "missing_usage")

    unknown_reason = usage.get("claude_usage_unknown_reason")
    if isinstance(unknown_reason, str) and unknown_reason.strip():
        reason_code = re.sub(r"[^a-z0-9_]+", "_", unknown_reason.strip().lower()).strip("_") or "unknown"
        status = "invalid" if reason_code == "malformed_cost_report" else "missing"
        return NormalizedUsage(None, None, None, None, None, "absent", status, f"claude_{reason_code}")

    rows = list(usage.values())
    if all(isinstance(row, Mapping) and "inputTokens" in row for row in rows):
        names = {"inputTokens": "input_tokens", "cacheReadInputTokens": "cache_read_input_tokens",
                 "cacheCreationInputTokens": "cache_creation_input_tokens", "outputTokens": "output_tokens"}
        # A counter that one model lacks is unknown for the run. The CLI leaves out cache creation when there is none.
        usage = {ours: sum(row[theirs] for row in rows) for theirs, ours in names.items()
                 if all(_valid_count(row.get(theirs)) is not None for row in rows)}
        return _normalize_claude_usage(usage)

    provider = _detect_usage_harness(usage, harness)
    if provider is None:
        return NormalizedUsage(None, None, None, None, None, "absent", "invalid", "unsupported_usage_shape")

    if provider == "codex":
        return _normalize_codex_usage(usage)
    if provider == "claude":
        return _normalize_claude_usage(usage)
    return _normalize_agy_usage(usage)


def _cache_state(value: int | None, *, invalid: bool) -> str:
    if invalid:
        return "invalid"
    if value is None:
        return "absent"
    return "known_zero" if value == 0 else "known"


def _status_and_reason(
    *,
    input_tokens: int | None,
    uncached_input_tokens: int | None,
    cache_read_tokens: int | None,
    output_tokens: int | None,
    has_invalid: bool,
    invalid_reason: str | None,
    cache_absent: bool,
) -> tuple[str, str | None]:
    if has_invalid:
        return "invalid", invalid_reason or "invalid_counter_value"
    core = (input_tokens, uncached_input_tokens, cache_read_tokens, output_tokens)
    if all(value is not None for value in core):
        return "complete", None
    if all(value is None for value in core):
        return "missing", "missing_usage_counters"
    if cache_absent:
        return "partial", "missing_cache_attribution"
    if output_tokens is None:
        return "partial", "missing_output_tokens"
    if input_tokens is None or uncached_input_tokens is None:
        return "partial", "missing_input_tokens"
    return "partial", "incomplete_usage_counters"


def _normalize_codex_usage(usage: Mapping[str, Any]) -> NormalizedUsage:
    input_invalid = _invalid_present(usage, "input_tokens")
    cached_invalid = _invalid_present(usage, "cached_input_tokens")
    output_invalid = _invalid_present(usage, "output_tokens")

    raw_input = _valid_count(usage.get("input_tokens"))
    raw_cached = _valid_count(usage.get("cached_input_tokens"))
    raw_output = _valid_count(usage.get("output_tokens"))

    if raw_input is not None and raw_cached is not None and raw_cached > raw_input:
        return NormalizedUsage(
            None, None, None, None, raw_output,
            "invalid", "invalid", "inclusive_cache_exceeds_input",
        )

    uncached = (raw_input - raw_cached) if (raw_input is not None and raw_cached is not None) else None
    has_invalid = input_invalid or cached_invalid or output_invalid
    cache_attr = _cache_state(raw_cached, invalid=cached_invalid)
    status, reason = _status_and_reason(
        input_tokens=raw_input,
        uncached_input_tokens=uncached,
        cache_read_tokens=raw_cached,
        output_tokens=raw_output,
        has_invalid=has_invalid,
        invalid_reason="invalid_codex_counter" if has_invalid else None,
        cache_absent=(raw_cached is None and not cached_invalid),
    )
    return NormalizedUsage(
        input_tokens=raw_input,
        uncached_input_tokens=uncached,
        cache_read_tokens=raw_cached,
        cache_write_tokens=None,
        output_tokens=raw_output,
        cache_attribution=cache_attr,
        usage_status=status,
        usage_unknown_reason=reason,
    )


def _normalize_claude_usage(usage: Mapping[str, Any]) -> NormalizedUsage:
    input_invalid = _invalid_present(usage, "input_tokens")
    cache_read_invalid = _invalid_present(usage, "cache_read_input_tokens")
    cache_create_invalid = _invalid_present(usage, "cache_creation_input_tokens")
    output_invalid = _invalid_present(usage, "output_tokens")

    raw_input = _valid_count(usage.get("input_tokens"))
    raw_cache_read = _valid_count(usage.get("cache_read_input_tokens"))
    raw_cache_create = _valid_count(usage.get("cache_creation_input_tokens"))
    raw_output = _valid_count(usage.get("output_tokens"))

    uncached = raw_input + (raw_cache_create or 0) if raw_input is not None and not cache_create_invalid else None
    total_input = (uncached + raw_cache_read) if (uncached is not None and raw_cache_read is not None) else None
    has_invalid = input_invalid or cache_read_invalid or cache_create_invalid or output_invalid
    cache_attr = _cache_state(raw_cache_read, invalid=cache_read_invalid)
    status, reason = _status_and_reason(
        input_tokens=total_input,
        uncached_input_tokens=uncached,
        cache_read_tokens=raw_cache_read,
        output_tokens=raw_output,
        has_invalid=has_invalid,
        invalid_reason="invalid_claude_counter" if has_invalid else None,
        cache_absent=(raw_cache_read is None and not cache_read_invalid),
    )
    return NormalizedUsage(
        input_tokens=total_input,
        uncached_input_tokens=uncached,
        cache_read_tokens=raw_cache_read,
        cache_write_tokens=raw_cache_create,
        output_tokens=raw_output,
        cache_attribution=cache_attr,
        usage_status=status,
        usage_unknown_reason=reason,
    )


def _normalize_agy_usage(usage: Mapping[str, Any]) -> NormalizedUsage:
    input_invalid = _invalid_present(usage, "input_tokens")
    cache_read_invalid = _invalid_present(usage, "cache_read_tokens")
    output_invalid = _invalid_present(usage, "output_tokens")
    thinking_invalid = _invalid_present(usage, "thinking_tokens")

    raw_input = _valid_count(usage.get("input_tokens"))
    raw_cache_read = _valid_count(usage.get("cache_read_tokens"))
    raw_output = _valid_count(usage.get("output_tokens"))
    raw_thinking = _valid_count(usage.get("thinking_tokens"))

    total_input = (raw_input + raw_cache_read) if (raw_input is not None and raw_cache_read is not None) else None
    total_output = (raw_output + (raw_thinking or 0)) if (raw_output is not None and not thinking_invalid) else None
    has_invalid = input_invalid or cache_read_invalid or output_invalid or thinking_invalid
    cache_attr = _cache_state(raw_cache_read, invalid=cache_read_invalid)
    status, reason = _status_and_reason(
        input_tokens=total_input,
        uncached_input_tokens=raw_input,
        cache_read_tokens=raw_cache_read,
        output_tokens=total_output,
        has_invalid=has_invalid,
        invalid_reason="invalid_agy_counter" if has_invalid else None,
        cache_absent=(raw_cache_read is None and not cache_read_invalid),
    )
    return NormalizedUsage(
        input_tokens=total_input,
        uncached_input_tokens=raw_input,
        cache_read_tokens=raw_cache_read,
        cache_write_tokens=None,
        output_tokens=total_output,
        cache_attribution=cache_attr,
        usage_status=status,
        usage_unknown_reason=reason,
    )


def coordinator_family(model: str | None) -> str:
    """Map a concrete coordinator model ID into the owner's Sol / Opus / Neon comparison families, or Grok's (on trial, #3980)."""
    if not isinstance(model, str) or not model or model == "unknown":
        return "unknown"
    folded = model.strip().casefold()
    if re.search(r"(?:^|[^a-z0-9])sol(?:$|[^a-z0-9])", folded):
        return "sol"
    if re.search(r"(?:^|[^a-z0-9])opus(?:$|[^a-z0-9])", folded):
        return "opus"
    if re.search(r"(?:^|[^a-z0-9])neon(?:$|[^a-z0-9])", folded):
        return "neon"
    if re.search(r"(?:^|[^a-z0-9])grok", folded):
        return "grok"
    return "other"


def _safe_task_id(value: object) -> str | None:
    if isinstance(value, str) and _TASK_ID_RE.fullmatch(value) and ".." not in value:
        return value
    return None


def _safe_run_nonce(value: object) -> str | None:
    if isinstance(value, str) and _RUN_NONCE_RE.fullmatch(value):
        return value
    return None


def _safe_stream_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > 120 or not cleaned.isprintable():
        return None
    return cleaned


def _load_expected_streams() -> tuple[list[ExpectedStream] | None, str | None]:
    try:
        data = load_config_data("coordinator_reporting.yaml")
        raw_streams = data.get("streams") if isinstance(data, Mapping) else None
        if not isinstance(raw_streams, list):
            return None, "config_invalid"
        parsed: list[ExpectedStream] = []
        seen: set[str] = set()
        for row in raw_streams:
            if not isinstance(row, Mapping):
                return None, "config_invalid"
            epic = row.get("epic")
            if type(epic) is not int or epic < 1:
                return None, "config_invalid"
            stream = f"epic:{epic}"
            if stream in seen:
                continue
            seen.add(stream)
            name = _safe_stream_name(row.get("name")) or stream
            silence = row.get("silence_minutes", _DEFAULT_SILENCE_MINUTES)
            silence_min = silence if (type(silence) is int and silence > 0) else _DEFAULT_SILENCE_MINUTES
            parsed.append(ExpectedStream(stream=stream, name=name, silence_minutes=silence_min))
        return parsed, None
    except Exception:
        return None, "config_unavailable"


def _anchor_timestamp(record: Mapping[str, Any]) -> datetime | None:
    """UTC timestamp placing a coordinator shift in one reporting day without shifting at settlement.

    Uses ``started_at`` (then ``requested_at``, then ``finished_at``) regardless of status so a shift
    that crosses 00:00 UTC stays in the day it started on across active-to-terminal replays.
    """
    for key in ("started_at", "requested_at", "finished_at"):
        parsed = _parse_utc(record.get(key))
        if parsed is not None:
            return parsed
    return None


def _classify_receipt_state(record: Mapping[str, Any], *, stream_valid: bool, identity_valid: bool) -> tuple[str, str | None]:
    if not identity_valid:
        return "ambiguous", "missing_identity"
    if not stream_valid:
        return "ambiguous", "invalid_orchestrator_stream"
    status = record.get("status")
    if not isinstance(status, str) or not status:
        return "ambiguous", "missing_status"
    if status in _ACTIVE_STATUSES:
        return "current", None
    if status == "done":
        return "final", None
    if status == "no_deliverable":
        if not counts_as_lost_work(record):
            return "final", None
        return "failed", None
    if status in _FAILED_TERMINAL_STATUSES:
        return "failed", None
    if status in TERMINAL:
        return "failed", None
    return "ambiguous", "unrecognized_status"


def _receipt_signature(record: Mapping[str, Any]) -> tuple[Any, ...]:
    """Substantive fields that must agree when two files hold the same ``(task_id, run_nonce)``."""
    try:
        stream = orchestrator_stream(record)
    except ValueError:
        stream = "__invalid__"
    harness = model_stats_rows.label(record.get("agent"))
    model = model_stats_rows.concrete_model(record)
    usage = normalize_usage(record.get("usage"), harness=harness)
    return (
        record.get("status"),
        stream,
        harness,
        model,
        usage.input_tokens,
        usage.uncached_input_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
        usage.output_tokens,
        usage.usage_status,
        _parse_utc(record.get("finished_at")),
    )


def _merge_duplicate_records(existing: dict[str, Any], incoming: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Resolve two records sharing ``(task_id, run_nonce)``.

    Returns ``(chosen_record, conflicted)``. Exact replays collapse cleanly; a terminal record supersedes
    an earlier active snapshot of the same run; conflicting terminal records flag ambiguity.
    """
    if _receipt_signature(existing) == _receipt_signature(incoming):
        return existing, False
    ex_active = existing.get("status") in _ACTIVE_STATUSES
    in_active = incoming.get("status") in _ACTIVE_STATUSES
    if ex_active and not in_active:
        return incoming, False
    if in_active and not ex_active:
        return existing, False
    return existing, True


def _load_task_store(tasks_dir: Path) -> tuple[list[dict[str, Any]], int, str | None]:
    """Read hot + archive task records without following symlinks on the root directory.

    Inside a Monitor collector cycle the records come from its shared inventory, which has
    already opened and parsed every file and keeps the fields this report reads. Opening them
    here again cost the collector a second full parse and the whole store in memory.
    """
    try:
        root_stat = os.lstat(tasks_dir)
    except FileNotFoundError:
        return [], 0, "tasks_dir_missing"
    except OSError:
        return [], 0, "tasks_dir_unreadable"
    if not stat.S_ISDIR(root_stat.st_mode):
        return [], 0, "tasks_dir_unreadable"
    if not os.access(tasks_dir, os.R_OK | os.X_OK):
        return [], 0, "tasks_dir_unreadable"

    records: list[dict[str, Any]] = []
    unreadable = 0
    seen_archive_check = tasks_dir / ARCHIVE_DIR_NAME
    try:
        archive_stat = os.lstat(seen_archive_check)
        if not stat.S_ISDIR(archive_stat.st_mode):
            unreadable += 1
    except FileNotFoundError:
        pass
    except OSError:
        unreadable += 1

    def on_error(_path: Path, err: OSError) -> None:
        nonlocal unreadable
        if getattr(err, "errno", None) != errno.ENOENT:
            unreadable += 1

    shared = collector_task_batch(tasks_dir) is not None
    for path in iter_task_records(tasks_dir, include_archive=True, on_error=on_error, report_non_regular=True):
        try:
            if shared:
                parsed = read_monitor_task(path, tasks_dir=tasks_dir, display_unknown_schema=True)
            else:
                resolved_path, raw = read_task_record_bytes(path, tasks_dir=tasks_dir)
                parsed = parse_task_record(resolved_path, raw, display_unknown_schema=True)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable += 1
            continue
        if parsed is not None:
            records.append(parsed)
    return records, unreadable, None


def _normalize_repo_key(raw_repo: object, raw_slug: object, repos: Mapping[str, Any] | None) -> str | None:
    by_slug: dict[str, str] = {}
    if repos:
        for key, repo in repos.items():
            for slug in getattr(repo, "slugs", ()):
                if isinstance(slug, str):
                    by_slug[slug.lower()] = str(key)
    if isinstance(raw_slug, str) and raw_slug.strip():
        folded = raw_slug.strip().lower()
        return by_slug.get(folded, folded)
    if isinstance(raw_repo, str) and raw_repo.strip():
        return raw_repo.strip()
    return None


def _parse_pr_ref(raw: object, default_repo: str | None, repos: Mapping[str, Any] | None) -> tuple[str, int] | None:
    if type(raw) is int and raw > 0 and default_repo:
        return default_repo, raw
    if not isinstance(raw, str):
        return None
    match = _PR_REF_RE.fullmatch(raw.strip())
    if match is None:
        return None
    slug, num_s = match.group(1), match.group(2)
    repo_key = _normalize_repo_key(default_repo, slug, repos)
    if not repo_key:
        return None
    return repo_key, int(num_s)


def _child_merged_prs(record: Mapping[str, Any], repos: Mapping[str, Any] | None) -> list[tuple[str, int]]:
    """Merged PR keys delivered by a settled non-review worker record."""
    if record.get("status") != "done":
        return []
    if record.get("mode") == "read-only" or review_typed(dict(record)):
        return []
    mode = record.get("mode")
    has_delivery = bool(record.get("delivery_pr") or record.get("delivery_prs"))
    if not ((isinstance(mode, str) and mode in WRITE_CAPABLE_MODES) or has_delivery):
        return []
    merge_sha = record.get("delivery_merge_sha")
    if not isinstance(merge_sha, str) or not _SHA40_RE.fullmatch(merge_sha):
        return []
    raw_options = record.get("options")
    options: Mapping[str, Any] = raw_options if isinstance(raw_options, Mapping) else {}
    default_repo = _normalize_repo_key(
        record.get("repo") or options.get("repo"),
        record.get("repository") or options.get("repository"),
        repos,
    )
    raw_refs = record.get("delivery_prs")
    refs: Sequence[object] = (
        raw_refs
        if isinstance(raw_refs, list) and raw_refs
        else ([record["delivery_pr"]] if record.get("delivery_pr") is not None else ())
    )
    found: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for raw in refs:
        parsed = _parse_pr_ref(raw, default_repo, repos)
        if parsed is not None and parsed not in seen:
            seen.add(parsed)
            found.append(parsed)
    return found


def _resolve_shift_owner(
    task: Mapping[str, Any],
    by_identity: Mapping[tuple[str, str], Mapping[str, Any]],
) -> tuple[str, str] | None:
    """Walk parent lineage from a child task to its owning coordinator shift ``(task_id, run_nonce)``."""
    if ORCHESTRATOR_KEY in task:
        return None
    curr: Mapping[str, Any] = task
    visited: set[tuple[str, str]] = set()
    if (tid := _safe_task_id(task.get("task_id"))) and (tn := _safe_run_nonce(task.get("run_nonce"))):
        visited.add((tid, tn))
    seen_streams: set[str] = set()
    for _depth in range(_MAX_PARENT_DEPTH):
        cid = _safe_task_id(curr.get("parent_task_id"))
        cnonce = _safe_run_nonce(curr.get("parent_run_nonce"))
        if not cid or not cnonce:
            return None
        cstream = curr.get("parent_stream")
        if cstream is not None:
            if not isinstance(cstream, str) or not cstream:
                return None
            seen_streams.add(cstream)
        key = (cid, cnonce)
        if key in visited:
            return None
        visited.add(key)
        parent = by_identity.get(key)
        if parent is None:
            return None
        if ORCHESTRATOR_KEY in parent:
            try:
                pstream = orchestrator_stream(parent)
            except ValueError:
                return None
            if pstream is None:
                return None
            if seen_streams and seen_streams != {pstream}:
                return None
            return key
        curr = parent
    return None


def _review_rounds_index(
    telemetry_events: Sequence[Mapping[str, Any]] | None,
    publications: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    repos: Mapping[str, Any] | None,
) -> tuple[dict[tuple[str, int], int], bool, str | None]:
    """Build ``(repo_key, pr) -> rounds_to_approval`` from telemetry events and published verdicts."""
    if telemetry_events is None and publications is None:
        return {}, False, "review_sources_unavailable"

    approved_rounds: dict[tuple[str, int], int] = {}
    for event in telemetry_events or ():
        if event.get("event_type") != emit.REVIEW_EVENT or event.get("verdict") != "APPROVED":
            continue
        repo_key = _normalize_repo_key(event.get("repo"), None, repos)
        pr = event.get("pr")
        rnd = event.get("review_round")
        if repo_key and type(pr) is int and pr > 0 and type(rnd) is int and rnd > 0:
            key = (repo_key, pr)
            approved_rounds[key] = max(approved_rounds.get(key, 0), rnd)

    by_pr_pubs: dict[tuple[str, int], list[tuple[datetime, str, str]]] = defaultdict(list)
    for entries in (publications or {}).values():
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            repo_key = _normalize_repo_key(None, entry.get("repository"), repos)
            pr = entry.get("pr")
            head = entry.get("head")
            verdict = entry.get("verdict")
            pub_at = _parse_utc(entry.get("published_at"))
            if repo_key and type(pr) is int and pr > 0 and isinstance(head, str) and isinstance(verdict, str) and pub_at is not None:
                by_pr_pubs[(repo_key, pr)].append((pub_at, head, verdict))

    pub_rounds: dict[tuple[str, int], int] = {}
    for key, items in by_pr_pubs.items():
        items.sort(key=lambda row: row[0])
        seen_heads: list[str] = []
        for _at, head, verdict in items:
            if head not in seen_heads:
                seen_heads.append(head)
            if verdict == "APPROVED":
                pub_rounds[key] = len(seen_heads)
                break

    merged: dict[tuple[str, int], int] = {**pub_rounds, **approved_rounds}
    return merged, True, None


def _extract_string_items(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        items = raw
    else:
        return ()
    cleaned: list[str] = []
    for item in items:
        normalized = " ".join(item.split()).strip()
        if normalized and normalized.casefold() not in _EMPTY_MARKERS:
            cleaned.append(normalized)
    return tuple(cleaned)


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON key")
    return out


def _read_fleet_comms_reports(
    batch_state: Path,
    task_ids: Sequence[str],
    window_start: datetime,
    window_end: datetime,
) -> tuple[dict[str, list[CoordinatorReportMessage]] | None, str | None]:
    """Read verified ``coordinator-report.v1`` messages from local Fleet Comms SQLite (read-only)."""
    plane_root = batch_state / "fleet-comms"
    db_path = plane_root / "comms.sqlite3"
    try:
        db_stat = os.lstat(db_path)
    except FileNotFoundError:
        return None, "fleet_comms_unavailable"
    except OSError:
        return None, "fleet_comms_unreadable"
    if not stat.S_ISREG(db_stat.st_mode):
        return None, "fleet_comms_unreadable"
    if not task_ids:
        return {}, None

    reports_by_task: dict[str, list[CoordinatorReportMessage]] = {tid: [] for tid in task_ids}
    task_id_set = set(task_ids)
    # Pad query end slightly so shifts starting before UTC midnight and finishing after midnight keep their reports.
    query_start = window_start.isoformat()
    query_end = (window_end + timedelta(days=1)).isoformat()
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None, "fleet_comms_unreadable"
    try:
        rows = conn.execute(
            """SELECT DISTINCT m.message_id, m.sender, m.body_artifact_id, m.created_at
               FROM comms_messages m
               JOIN authority_deliveries d ON d.message_id = m.message_id
               JOIN artifacts a ON a.artifact_id = m.body_artifact_id
               WHERE m.kind = 'status'
                 AND d.recipient = 'claude-cto'
                 AND a.bytes <= ?
                 AND julianday(m.created_at) BETWEEN julianday(?) AND julianday(?)
               ORDER BY m.created_at ASC, m.message_id ASC""",
            (_MAX_REPORT_BYTES, query_start, query_end),
        ).fetchall()
    except sqlite3.Error:
        return None, "fleet_comms_unreadable"
    finally:
        conn.close()

    try:
        with ArtifactStore.open_readonly(plane_root) as artifacts:
            for row in rows:
                sender = str(row["sender"])
                if sender not in task_id_set:
                    continue
                created_at = _parse_utc(row["created_at"])
                if created_at is None:
                    continue
                raw = artifacts.read_bytes(row["body_artifact_id"])
                try:
                    payload = json_depth.loads(raw, max_depth=3, object_pairs_hook=_unique_json_pairs)
                except (ValueError, RecursionError):
                    continue
                if (
                    not isinstance(payload, dict)
                    or set(payload) != (_REPORT_FIELDS | {"schema"})
                    or payload.get("schema") != "coordinator-report.v1"
                ):
                    continue
                reports_by_task[sender].append(
                    CoordinatorReportMessage(
                        created_at=created_at,
                        landed=_extract_string_items(payload.get("landed")),
                        stuck=_extract_string_items(payload.get("stuck")),
                    )
                )
    except (OSError, ValueError, RuntimeError, ArtifactStoreError):
        return None, "fleet_comms_unreadable"
    return reports_by_task, None


def _missed_reports_for_shift(
    started_at: datetime | None,
    ended_at: datetime | None,
    report_times: Sequence[datetime],
    silence_minutes: int,
) -> int | None:
    """Count reporting intervals exceeding ``silence_minutes`` across ``[started_at, ended_at]``."""
    if started_at is None or ended_at is None or ended_at <= started_at or silence_minutes <= 0:
        return None
    cadence_s = float(silence_minutes * 60)
    in_shift = sorted(ts for ts in report_times if started_at <= ts <= ended_at)
    points = [started_at, *in_shift, ended_at]
    missed = 0
    for left, right in itertools.pairwise(points):
        gap_s = (right - left).total_seconds()
        if gap_s > cadence_s:
            missed += math.ceil(gap_s / cadence_s) - 1
    return missed


def _count_aggregate(values: Sequence[int | None]) -> dict[str, Any]:
    denom = len(values)
    present = [value for value in values if value is not None]
    known = len(present)
    unknown = denom - known
    complete = denom > 0 and unknown == 0
    return {
        "total": sum(present) if complete else None,
        "known_sum": sum(present) if known > 0 else None,
        "denominator": denom,
        "known": known,
        "unknown": unknown,
        "unknown_share": round(unknown / denom, 4) if denom else None,
        "complete": complete,
    }


def _peak_aggregate(values: Sequence[int | None]) -> dict[str, Any]:
    """Highest single-shift peak. Peaks of separate shifts never add up, so this has no total."""
    counts = _count_aggregate(values)
    del counts["total"], counts["known_sum"]
    highest = max((value for value in values if value is not None), default=None)
    return {"max": highest if counts["complete"] else None, "known_max": highest, **counts}


def _rounds_aggregate(pairs: Sequence[tuple[int, int, int]]) -> dict[str, Any]:
    """Aggregate ``(rounds_sum, known_prs, total_prs)`` across shifts into one weighted mean."""
    total_prs = sum(item[2] for item in pairs)
    known_prs = sum(item[1] for item in pairs)
    unknown_prs = total_prs - known_prs
    rounds_sum = sum(item[0] for item in pairs)
    return {
        "mean": round(rounds_sum / known_prs, 2) if known_prs > 0 else None,
        "denominator_prs": total_prs,
        "known_prs": known_prs,
        "unknown_prs": unknown_prs,
        "unknown_share": round(unknown_prs / total_prs, 4) if total_prs > 0 else None,
        "complete": total_prs > 0 and unknown_prs == 0,
    }


def _aggregate_group(
    shifts: Sequence[Mapping[str, Any]],
    rounds_meta: Mapping[int, tuple[int, int, int]],
    indices: Sequence[int],
) -> dict[str, Any]:
    receipt_counts = {state: 0 for state in RECEIPT_STATES}
    for shift in shifts:
        state = shift["receipt_state"]
        if state in receipt_counts:
            receipt_counts[state] += 1
    tokens_block = {
        key: _count_aggregate([shift["tokens"][key] for shift in shifts])
        for key in ("input_tokens", "uncached_input_tokens", "cache_read_tokens", "output_tokens")
    }
    output_block = {
        "owner_visible_results_landed": _count_aggregate([shift["output"]["owner_visible_results_landed"] for shift in shifts]),
        "prs_merged": _count_aggregate([shift["output"]["prs_merged"] for shift in shifts]),
        "review_rounds_to_approval": _rounds_aggregate([rounds_meta[idx] for idx in indices if idx in rounds_meta]),
        "owner_corrections": _count_aggregate([shift["output"]["owner_corrections"] for shift in shifts]),
        "missed_reports": _count_aggregate([shift["output"]["missed_reports"] for shift in shifts]),
        "repeated_blockers": _count_aggregate([shift["output"]["repeated_blockers"] for shift in shifts]),
    }
    return {
        "shifts": len(shifts),
        "by_receipt_state": receipt_counts,
        "tokens": tokens_block,
        "resources": {
            "cpu_time_usec": _count_aggregate([shift["resources"]["cpu_time_usec"] for shift in shifts]),
            "peak_memory_bytes": _peak_aggregate([shift["resources"]["peak_memory_bytes"] for shift in shifts]),
        },
        "output": output_block,
    }


def build_coordinator_shifts(
    batch_state: Path,
    *,
    until: datetime,
    report_day: date | str | None = None,
    tasks_dir: Path | None = None,
    repos: Mapping[str, Any] | None = None,
    telemetry_events: Sequence[Mapping[str, Any]] | None = None,
    publications: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    expected_streams: Sequence[ExpectedStream] | None = None,
    coordinator_reports: Callable[[Sequence[str], datetime, datetime], Mapping[str, Sequence[CoordinatorReportMessage]] | None] | None = None,
    owner_corrections: Callable[[Sequence[tuple[str, str]], datetime, datetime], Mapping[tuple[str, str], int | None] | None] | None = None,
) -> dict[str, Any]:
    """Build the daily coordinator shift token and output report for one UTC reporting day."""
    resolved_day = resolve_report_day(until, report_day)
    win_start, win_end = day_window(resolved_day)
    idempotency = delivery_idempotency_key(resolved_day)
    resolved_tasks_dir = tasks_dir if tasks_dir is not None else batch_state / "tasks"
    if repos is None:
        try:
            repos = emit.load_fleet_repos()
        except Exception:
            repos = {}

    raw_records, unreadable_records, tasks_error = _load_task_store(resolved_tasks_dir)
    if expected_streams is not None:
        expected_list: list[ExpectedStream] | None = list(expected_streams)
        expected_error: str | None = None
    else:
        expected_list, expected_error = _load_expected_streams()

    if tasks_error is not None:
        return {
            "schema_version": REPORT_SCHEMA,
            "withheld": False,
            "available": False,
            "reason": tasks_error,
            "report_day": resolved_day.isoformat(),
            "window": {"since": _iso(win_start), "until": _iso(win_end)},
            "delivery_idempotency_key": idempotency,
            "denominator": None,
            "sources": {
                "task_records": {"available": False, "complete": False, "reason": tasks_error},
                "expected_streams": {"available": expected_list is not None, "reason": expected_error},
                "review_rounds": {"available": False, "reason": tasks_error},
                "coordinator_reports": {"available": False, "reason": tasks_error},
                "owner_corrections": {"available": False, "reason": tasks_error},
            },
            "totals": None,
            "by_coordinator_family": {},
            "shifts": [],
        }

    expected_by_stream: dict[str, ExpectedStream] = {item.stream: item for item in (expected_list or ())}

    # Partition records into coordinator shifts vs non-coordinator workers; deduplicate by (task_id, run_nonce).
    by_identity: dict[tuple[str, str], dict[str, Any]] = {}
    coordinator_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    conflicted_keys: set[tuple[str, str]] = set()
    identityless_coordinators: list[dict[str, Any]] = []
    duplicate_collapsed = 0
    child_workers_excluded = 0

    for record in raw_records:
        tid = _safe_task_id(record.get("task_id"))
        nonce = _safe_run_nonce(record.get("run_nonce"))
        is_coord = ORCHESTRATOR_KEY in record
        if not is_coord:
            child_workers_excluded += 1
            if tid and nonce:
                existing = by_identity.get((tid, nonce))
                if existing is None or (existing.get("status") in _ACTIVE_STATUSES and record.get("status") not in _ACTIVE_STATUSES):
                    by_identity[(tid, nonce)] = record
            continue
        if tid and nonce:
            key = (tid, nonce)
            if key in coordinator_by_key:
                chosen, conflicted = _merge_duplicate_records(coordinator_by_key[key], record)
                coordinator_by_key[key] = chosen
                by_identity[key] = chosen
                if conflicted:
                    conflicted_keys.add(key)
                else:
                    duplicate_collapsed += 1
            else:
                coordinator_by_key[key] = record
                by_identity[key] = record
        else:
            identityless_coordinators.append(record)

    # Filter coordinator shifts to the UTC reporting day [win_start, win_end).
    in_day_entries: list[tuple[tuple[str, str] | None, dict[str, Any], bool]] = []
    unassigned_timestamp_shifts = 0

    for key, record in coordinator_by_key.items():
        anchor = _anchor_timestamp(record)
        if anchor is None:
            unassigned_timestamp_shifts += 1
            continue
        if win_start <= anchor < win_end:
            in_day_entries.append((key, record, key in conflicted_keys))

    for record in identityless_coordinators:
        anchor = _anchor_timestamp(record)
        if anchor is None:
            unassigned_timestamp_shifts += 1
            continue
        if win_start <= anchor < win_end:
            in_day_entries.append((None, record, False))

    # Attribute merged PRs from child workers (and settled telemetry events) to owning coordinator shifts.
    prs_by_shift: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)
    in_day_keys = {key for key, _rec, _conf in in_day_entries if key is not None}
    for record in by_identity.values():
        if ORCHESTRATOR_KEY in record:
            continue
        owner_key = _resolve_shift_owner(record, by_identity)
        if owner_key in in_day_keys:
            for pr_key in _child_merged_prs(record, repos):
                prs_by_shift[owner_key].add(pr_key)

    for event in telemetry_events or ():
        if event.get("event_type") != emit.SETTLEMENT_EVENT or event.get("mode") == "read-only":
            continue
        ptid = _safe_task_id(event.get("parent_task_id"))
        pnonce = _safe_run_nonce(event.get("parent_run_nonce"))
        if ptid and pnonce and (ptid, pnonce) in in_day_keys:
            repo_key = _normalize_repo_key(event.get("repo"), None, repos)
            for pr_num in event.get("delivery_prs") or ():
                if repo_key and type(pr_num) is int and pr_num > 0:
                    prs_by_shift[(ptid, pnonce)].add((repo_key, pr_num))

    review_rounds_map, review_available, review_reason = _review_rounds_index(telemetry_events, publications, repos)

    # Read optional Fleet Comms coordinator-report.v1 messages for in-day shifts.
    in_day_task_ids = sorted({key[0] for key in in_day_keys})
    reports_map: Mapping[str, Sequence[CoordinatorReportMessage]] | None
    reports_reason: str | None
    if coordinator_reports is not None:
        try:
            reports_map = coordinator_reports(in_day_task_ids, win_start, win_end)
            reports_reason = None if reports_map is not None else "source_unavailable"
        except Exception:
            reports_map = None
            reports_reason = "source_unavailable"
    else:
        reports_map, reports_reason = _read_fleet_comms_reports(batch_state, in_day_task_ids, win_start, win_end)
    reports_available = reports_map is not None

    # Read optional owner corrections (no built-in per-shift ledger yet -> unknown rather than zero).
    corrections_map: Mapping[tuple[str, str], int | None] | None = None
    corrections_reason: str | None = "no_recorded_source"
    if owner_corrections is not None:
        try:
            corrections_map = owner_corrections(sorted(in_day_keys), win_start, win_end)
            corrections_reason = None if corrections_map is not None else "source_unavailable"
        except Exception:
            corrections_map = None
            corrections_reason = "source_unavailable"
    corrections_available = corrections_map is not None

    # Sort shifts chronologically within each stream so repeated blockers across same-day shifts are deterministic.
    def _sort_entry(item: tuple[tuple[str, str] | None, dict[str, Any], bool]) -> tuple[str, str, str, str]:
        key, rec, _conf = item
        try:
            st = orchestrator_stream(rec) or "~"
        except ValueError:
            st = "~"
        started = _parse_utc(rec.get("started_at"))
        return (st, _iso(started) if started else "", key[0] if key else "", key[1] if key else "")

    in_day_entries.sort(key=_sort_entry)

    shifts: list[dict[str, Any]] = []
    rounds_meta: dict[int, tuple[int, int, int]] = {}
    covered_streams: set[str] = set()
    seen_blockers_by_stream: dict[str, set[str]] = defaultdict(set)
    effective_end = min(until.astimezone(UTC), win_end)

    for entry_key, record, conflicted in in_day_entries:
        try:
            stream = orchestrator_stream(record)
            stream_valid = stream is not None
        except ValueError:
            stream = None
            stream_valid = False

        if stream is not None:
            covered_streams.add(stream)

        harness = model_stats_rows.label(record.get("agent"))
        model = model_stats_rows.concrete_model(record)
        coord_fam = coordinator_family(model)
        mod_fam = normalize_family(model if model != "unknown" else harness).value
        started_dt = _parse_utc(record.get("started_at"))
        finished_dt = _parse_utc(record.get("finished_at"))

        ambiguity_reason: str | None
        if conflicted:
            receipt_state = "ambiguous"
            ambiguity_reason = "conflicting_duplicate_receipts"
            usage = NormalizedUsage(None, None, None, None, None, "invalid", "invalid", "conflicting_duplicate_receipts")
        else:
            receipt_state, ambiguity_reason = _classify_receipt_state(
                record, stream_valid=stream_valid, identity_valid=(entry_key is not None),
            )
            usage = normalize_usage(record.get("usage"), harness=harness)

        exp = expected_by_stream.get(stream) if stream is not None else None
        status_raw = record.get("status")
        status_label = model_stats_rows.label(status_raw) if isinstance(status_raw, str) and status_raw else None

        # Output metrics for this shift.
        if entry_key is not None and receipt_state != "ambiguous":
            merged_prs = prs_by_shift.get(entry_key, set())
            merged_count = len(merged_prs)
            prs_merged: int | None = merged_count
            if review_available:
                known_rounds = [review_rounds_map[pr_key] for pr_key in merged_prs if pr_key in review_rounds_map]
                total_prs_n = merged_count
                known_prs_n = len(known_rounds)
                rounds_mean: float | None = round(sum(known_rounds) / known_prs_n, 2) if known_prs_n > 0 else None
                rounds_meta[len(shifts)] = (sum(known_rounds), known_prs_n, total_prs_n)
                rounds_known_out: int | None = known_prs_n
                rounds_total_out: int | None = total_prs_n
            else:
                rounds_mean = None
                rounds_known_out = None
                rounds_total_out = None

            if reports_available and reports_map is not None:
                shift_end = finished_dt if finished_dt is not None else effective_end
                raw_msgs = reports_map.get(entry_key[0], ())
                msgs = [
                    msg for msg in raw_msgs
                    if (started_dt is None or msg.created_at >= started_dt) and msg.created_at <= shift_end
                ]
                silence_min = exp.silence_minutes if exp is not None else _DEFAULT_SILENCE_MINUTES
                missed_reports = _missed_reports_for_shift(
                    started_dt, shift_end, [msg.created_at for msg in msgs], silence_min,
                )
                landed_items = {item.casefold() for msg in msgs for item in msg.landed}
                results_landed: int | None = max(merged_count, len(landed_items))
                stream_key = stream or entry_key[0]
                repeats = 0
                for msg in msgs:
                    for blocker in msg.stuck:
                        norm_blocker = blocker.casefold()
                        if norm_blocker in seen_blockers_by_stream[stream_key]:
                            repeats += 1
                        else:
                            seen_blockers_by_stream[stream_key].add(norm_blocker)
                repeated_blockers: int | None = repeats
            else:
                missed_reports = None
                repeated_blockers = None
                results_landed = None

            if corrections_available and corrections_map is not None:
                raw_corr = corrections_map.get(entry_key)
                owner_corr: int | None = _valid_count(raw_corr) if raw_corr is not None else None
            else:
                owner_corr = None
        else:
            prs_merged = None
            results_landed = None
            rounds_mean = None
            rounds_known_out = None
            rounds_total_out = None
            missed_reports = None
            repeated_blockers = None
            owner_corr = None

        shifts.append({
            "task_id": entry_key[0] if entry_key is not None else _safe_task_id(record.get("task_id")),
            "run_nonce": entry_key[1] if entry_key is not None else _safe_run_nonce(record.get("run_nonce")),
            "stream": stream,
            "stream_name": exp.name if exp is not None else None,
            "expected_stream": exp is not None,
            "model": model if model != "unknown" else None,
            "harness": harness if harness != "unknown" else None,
            "coordinator_family": coord_fam,
            "model_family": mod_fam,
            "status": status_label,
            "receipt_state": receipt_state,
            "ambiguity_reason": ambiguity_reason,
            "started_at": _iso(started_dt) if started_dt is not None else None,
            "finished_at": _iso(finished_dt) if finished_dt is not None else None,
            "tokens": usage.as_dict(),
            "resources": _shift_resources({} if conflicted else record),
            "output": {
                "owner_visible_results_landed": results_landed,
                "prs_merged": prs_merged,
                "review_rounds_to_approval": rounds_mean,
                "review_rounds_known_prs": rounds_known_out,
                "review_rounds_total_prs": rounds_total_out,
                "owner_corrections": owner_corr,
                "missed_reports": missed_reports,
                "repeated_blockers": repeated_blockers,
            },
        })

    # Add unreported rows for any expected stream with zero recorded shifts in this UTC day.
    unreported_count = 0
    if expected_list is not None:
        for exp in sorted(expected_list, key=lambda item: item.stream):
            if exp.stream in covered_streams:
                continue
            unreported_count += 1
            shifts.append({
                "task_id": None,
                "run_nonce": None,
                "stream": exp.stream,
                "stream_name": exp.name,
                "expected_stream": True,
                "model": None,
                "harness": None,
                "coordinator_family": "unknown",
                "model_family": Family.UNKNOWN.value,
                "status": None,
                "receipt_state": "unreported",
                "ambiguity_reason": None,
                "started_at": None,
                "finished_at": None,
                "tokens": NormalizedUsage(None, None, None, None, None, "absent", "missing", "unreported_shift").as_dict(),
                "resources": _shift_resources({}),
                "output": {
                    "owner_visible_results_landed": None,
                    "prs_merged": None,
                    "review_rounds_to_approval": None,
                    "review_rounds_known_prs": None,
                    "review_rounds_total_prs": None,
                    "owner_corrections": None,
                    "missed_reports": None,
                    "repeated_blockers": None,
                },
            })

    # Re-sort combined shifts deterministically while keeping rounds_meta indices aligned.
    order = sorted(
        range(len(shifts)),
        key=lambda idx: (
            shifts[idx]["stream"] or "~",
            shifts[idx]["started_at"] or "",
            shifts[idx]["task_id"] or "",
            shifts[idx]["run_nonce"] or "",
        ),
    )
    ordered_shifts = [shifts[idx] for idx in order]
    ordered_rounds_meta = {
        new_idx: rounds_meta[old_idx]
        for new_idx, old_idx in enumerate(order)
        if old_idx in rounds_meta
    }

    recorded_count = sum(1 for row in ordered_shifts if row["receipt_state"] != "unreported")
    state_counts = Counter(row["receipt_state"] for row in ordered_shifts)
    by_receipt_state = {state: state_counts.get(state, 0) for state in RECEIPT_STATES}

    totals = _aggregate_group(ordered_shifts, ordered_rounds_meta, list(range(len(ordered_shifts))))
    totals["recorded_shifts"] = recorded_count

    # Always emit Sol, Opus, Neon rollups for direct comparison, plus other/unknown if present among recorded shifts.
    family_indices: dict[str, list[int]] = {fam: [] for fam in COORDINATOR_FAMILIES}
    for idx, row in enumerate(ordered_shifts):
        if row["receipt_state"] == "unreported":
            continue
        fam = row["coordinator_family"]
        family_indices.setdefault(fam, []).append(idx)

    by_family: dict[str, dict[str, Any]] = {}
    for fam in (*COORDINATOR_FAMILIES, *(k for k in sorted(family_indices) if k not in COORDINATOR_FAMILIES)):
        idxs = family_indices.get(fam, [])
        fam_shifts = [ordered_shifts[i] for i in idxs]
        by_family[fam] = {
            "coordinator_family": fam,
            **_aggregate_group(fam_shifts, ordered_rounds_meta, idxs),
        }

    expected_total = len(expected_list) if expected_list is not None else None
    expected_covered = (
        sum(1 for exp in expected_list if exp.stream in covered_streams)
        if expected_list is not None
        else None
    )

    return {
        "schema_version": REPORT_SCHEMA,
        "withheld": False,
        "available": True,
        "reason": None,
        "report_day": resolved_day.isoformat(),
        "window": {"since": _iso(win_start), "until": _iso(win_end)},
        "delivery_idempotency_key": idempotency,
        "denominator": {
            "total_shifts": len(ordered_shifts),
            "recorded_shifts": recorded_count,
            "expected_streams_total": expected_total,
            "expected_streams_covered": expected_covered,
            "unreported_expected_streams": unreported_count if expected_list is not None else None,
            "child_workers_excluded": child_workers_excluded,
            "duplicate_receipts_collapsed": duplicate_collapsed,
            "unassigned_timestamp_shifts": unassigned_timestamp_shifts,
            "unreadable_task_records": unreadable_records,
            "complete": (
                unreadable_records == 0
                and unassigned_timestamp_shifts == 0
                and expected_list is not None
            ),
            "by_receipt_state": by_receipt_state,
        },
        "sources": {
            "task_records": {
                "available": True,
                "complete": unreadable_records == 0,
                "reason": "unreadable_task_records" if unreadable_records else None,
            },
            "expected_streams": {"available": expected_list is not None, "reason": expected_error},
            "review_rounds": {"available": review_available, "reason": review_reason},
            "coordinator_reports": {"available": reports_available, "reason": reports_reason},
            "owner_corrections": {"available": corrections_available, "reason": corrections_reason},
        },
        "totals": totals,
        "by_coordinator_family": by_family,
        "shifts": ordered_shifts,
    }


def _fmt_int(value: int | None) -> str:
    return "unknown" if value is None else f"{value:,}"


def _fmt_cpu(value: int | None) -> str:
    return "unknown" if value is None else f"{value / 1_000_000:,.1f}s"


def _fmt_memory(value: int | None) -> str:
    return "unknown" if value is None else f"{value / 2**20:,.0f}MiB"


def _fmt_agg_int(
    block: Mapping[str, Any], *, fmt: Callable[[int | None], str] = _fmt_int,
    whole: str = "total", partial: str = "known_sum",
) -> str:
    if block.get("complete") and block.get(whole) is not None:
        return fmt(block[whole])
    known = int(block.get("known") or 0)
    denom = int(block.get("denominator") or 0)
    if denom == 0:
        return "n/a (0 shifts)"
    if known == 0:
        return f"unknown (0/{denom} known)"
    return f"unknown (known {fmt(block[partial])} across {known}/{denom})"


def _fmt_agg_resources(block: Mapping[str, Any]) -> str:
    peak = _fmt_agg_int(block["peak_memory_bytes"], fmt=_fmt_memory, whole="max", partial="known_max")
    return f"cpu={_fmt_agg_int(block['cpu_time_usec'], fmt=_fmt_cpu)}, max_peak_memory={peak}"


def _fmt_rounds(block: Mapping[str, Any]) -> str:
    mean = block.get("mean")
    known = int(block.get("known_prs") or 0)
    total = int(block.get("denominator_prs") or 0)
    if total == 0:
        return "n/a (0 PRs)"
    if mean is None:
        return f"unknown (0/{total} PRs)"
    if known < total:
        return f"{mean:.2f} ({known}/{total} PRs)"
    return f"{mean:.2f} ({known} PRs)"


def render_coordinator_shifts(section: Mapping[str, Any]) -> list[str]:
    """Render concise plain text for the daily process report."""
    day = section.get("report_day") or "unknown"
    if section.get("withheld"):
        return ["", f"Coordinator shifts ({day} UTC): withheld ({section.get('reason') or 'unknown'})."]
    if not section.get("available"):
        return ["", f"Coordinator shifts ({day} UTC): unavailable ({section.get('reason') or 'unknown'})."]

    window = section.get("window") or {}
    denom = section.get("denominator") or {}
    states = denom.get("by_receipt_state") or {}
    totals = section.get("totals") or {}
    tok_totals = totals.get("tokens") or {}
    out_totals = totals.get("output") or {}

    header = (
        f"Coordinator shifts ({day} UTC, {window.get('since')} to {window.get('until')}, "
        f"key={section.get('delivery_idempotency_key')}):"
    )
    receipt_summary = ", ".join(f"{state}={states.get(state, 0)}" for state in RECEIPT_STATES)
    denom_line = (
        f"Denominator: {denom.get('total_shifts')} shifts ({denom.get('recorded_shifts')} recorded, "
        f"expected streams covered={denom.get('expected_streams_covered')}/{denom.get('expected_streams_total')}, "
        f"complete={denom.get('complete')}); {receipt_summary}; "
        f"child workers excluded={denom.get('child_workers_excluded')}, "
        f"duplicates collapsed={denom.get('duplicate_receipts_collapsed')}, "
        f"unreadable={denom.get('unreadable_task_records')}."
    )
    totals_line = (
        "Coordinator totals: "
        f"input={_fmt_agg_int(tok_totals['input_tokens'])}, "
        f"uncached={_fmt_agg_int(tok_totals['uncached_input_tokens'])}, "
        f"cache_read={_fmt_agg_int(tok_totals['cache_read_tokens'])}, "
        f"output={_fmt_agg_int(tok_totals['output_tokens'])} | "
        f"{_fmt_agg_resources(totals['resources'])} | "
        f"results={_fmt_agg_int(out_totals['owner_visible_results_landed'])}, "
        f"prs_merged={_fmt_agg_int(out_totals['prs_merged'])}, "
        f"review_rounds={_fmt_rounds(out_totals['review_rounds_to_approval'])}, "
        f"owner_corrections={_fmt_agg_int(out_totals['owner_corrections'])}, "
        f"missed_reports={_fmt_agg_int(out_totals['missed_reports'])}, "
        f"repeated_blockers={_fmt_agg_int(out_totals['repeated_blockers'])}."
    )
    lines = ["", header, denom_line, totals_line, "By coordinator family (Sol vs Opus vs Neon):"]
    for fam, block in (section.get("by_coordinator_family") or {}).items():
        ftok = block["tokens"]
        fout = block["output"]
        lines.append(
            f"  {fam}: shifts={block['shifts']} "
            f"input={_fmt_agg_int(ftok['input_tokens'])} "
            f"uncached={_fmt_agg_int(ftok['uncached_input_tokens'])} "
            f"cache_read={_fmt_agg_int(ftok['cache_read_tokens'])} "
            f"output={_fmt_agg_int(ftok['output_tokens'])} | "
            f"{_fmt_agg_resources(block['resources'])} | "
            f"results={_fmt_agg_int(fout['owner_visible_results_landed'])} "
            f"prs_merged={_fmt_agg_int(fout['prs_merged'])} "
            f"review_rounds={_fmt_rounds(fout['review_rounds_to_approval'])} "
            f"owner_corrections={_fmt_agg_int(fout['owner_corrections'])} "
            f"missed_reports={_fmt_agg_int(fout['missed_reports'])} "
            f"repeated_blockers={_fmt_agg_int(fout['repeated_blockers'])}"
        )

    lines.append("Shifts:")
    shifts = section.get("shifts") or []
    if not shifts:
        lines.append("  none")
    for row in shifts:
        tok = row["tokens"]
        out = row["output"]
        identity = f"{row['task_id'] or 'unreported'} ({row['run_nonce'] or 'none'})"
        seat = f"{row['harness'] or 'unknown'}/{row['model'] or 'unknown'} [{row['coordinator_family']}]"
        rounds_text = (
            "unknown"
            if out["review_rounds_to_approval"] is None
            else f"{out['review_rounds_to_approval']:.2f}"
        )
        lines.append(
            f"  {row['stream'] or 'unknown'} | {identity} | {seat} | {row['receipt_state']} | "
            f"input={_fmt_int(tok['input_tokens'])} uncached={_fmt_int(tok['uncached_input_tokens'])} "
            f"cache_read={_fmt_int(tok['cache_read_tokens'])} ({tok['cache_attribution']}) "
            f"output={_fmt_int(tok['output_tokens'])} | "
            f"cpu={_fmt_cpu(row['resources']['cpu_time_usec'])} "
            f"peak_memory={_fmt_memory(row['resources']['peak_memory_bytes'])} | "
            f"results={_fmt_int(out['owner_visible_results_landed'])} "
            f"prs={_fmt_int(out['prs_merged'])} rounds={rounds_text} "
            f"corr={_fmt_int(out['owner_corrections'])} missed={_fmt_int(out['missed_reports'])} "
            f"repeats={_fmt_int(out['repeated_blockers'])}"
        )

    unavailable = [
        f"{name} ({info.get('reason') or 'unavailable'})"
        for name, info in (section.get("sources") or {}).items()
        if isinstance(info, Mapping) and not info.get("available")
    ]
    if unavailable:
        lines.append("Unavailable shift sources (reported as unknown): " + ", ".join(unavailable) + ".")
    return lines
