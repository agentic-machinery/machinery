"""Burn per subscription pool in percentage points per hour, and the tasks that cause it (#2955).

The Monitor's routing-budget build calls :func:`collect` once; the Subscriptions page, the Prometheus
exporter and ``account_watch`` all read that one result, so a number and its named cause always agree.

Burn compares the pool's current meter reading with the samples ``quota_history`` already records every ten
minutes from the same meter. Task tokens come from task records and, while a task runs, from the harness's own
session file. Codex, Claude and AGY report usage per request there; every other harness reports it only when
the task settles and is labelled so. Whatever is not measured is ``None`` with a reason, never zero.

A consumer's share is its part of the pool's measured tokens (cached input included, because a long context
read again on every request is exactly what drains a pool). Providers do not publish how they weight tokens
against an allowance, so a share is not a share of the percentage points.
"""

from __future__ import annotations

import itertools
import logging
import math
import os
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from prometheus_client.core import GaugeMetricFamily

from lu_machinery.agent_identity import normalize_seat
from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, codex_account_home
from lu_machinery.api import model_stats_rows, panel_values
from lu_machinery.api.telemetry.transcript_tokens import codex_rollout_paths
from lu_machinery.common import json_depth, task_log_io
from lu_machinery.common.task_store_paths import collector_task_batch, read_cached_task_record
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.fleet import quota_history
from lu_machinery.fleet.account_watch import POOL_HISTORY_SLOT, RESET_MATCH_TOLERANCE_S
from lu_machinery.orchestration.dispatch_admission import ORCHESTRATOR_KEY, orchestrator_stream
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME, iter_task_records, read_listed_task_record
from lu_machinery.telemetry import emit
from lu_machinery.telemetry import reader as telemetry_reader
from lu_machinery.telemetry.coordinator_shift_report import normalize_usage

WINDOWS = {"15m": 900.0, "1h": 3600.0}
ROLES = ("coordinator", "worker", "reviewer", "reader")
READING_STATES = quota_history.STATUSES
BURN_REASONS = frozenset({"reading_stale", "reading_unknown", "no_baseline", "reset_in_window"})
TOKEN_FIELDS = ("input_tokens", "uncached_input_tokens", "output_tokens", "reasoning_tokens")
TOP_CONSUMERS = 5
PRIVATE_TASK = "private task"

_ACTIVE = frozenset({"running", "spawning"})
_CONSUMER_WINDOW = timedelta(seconds=WINDOWS["1h"])
# A running record this far past its own deadline belongs to a process that died without settling.
_DEADLINE_SLACK_S, _DEFAULT_DEADLINE_S = 900.0, 86400.0
# Session files grow to hundreds of megabytes. One pass over all of them reads at most this much; the next continues.
_PASS_BYTES = 512 * 1024 * 1024
_MAX_LINE_BYTES = 16 * 1024 * 1024
_MAX_TASK_ROWS = 300
_SKIP_CHUNK_BYTES = 65536  # not-a-parameter: streaming skip buffer size for compressed session resume
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_LANE_RE = re.compile(r"epic:[1-9][0-9]{0,9}")
_LOG = logging.getLogger(__name__)


# --- burn ---------------------------------------------------------------------------------------------


_Point = tuple[datetime, float, datetime | None]


def _points(samples: list[dict[str, Any]], slot: str, end: _Point) -> tuple[list[_Point], datetime | None]:
    """Readings since the last cut and the earliest time its refill could have occurred."""
    seen: dict[datetime, _Point] = {}
    for sample in samples:
        if sample["slot"] == slot and sample["window"] == "weekly" and sample["status"] == "known":
            at = quota_history._moment(sample["source_observed_at"])
            if at is not None and at < end[0]:
                seen[at] = (at, float(sample["used_percent"]), quota_history._moment(sample["resets_at"]))
    points = [*sorted(seen.values(), key=lambda point: point[0]), end]
    start = 0
    refill_at = None
    for index in range(1, len(points)):
        (previous, before, old_reset), (at, used, reset) = points[index - 1], points[index]
        moved = old_reset and reset and abs((reset - old_reset).total_seconds()) > RESET_MATCH_TOLERANCE_S
        if used < before or moved:
            start = index
            # A drop between readings only proves a refill inside a window that covers the gap.
            # Keep an earlier refill when a later cut is only a reset-timestamp shift.
            if used < before:
                refill_at = previous
            if old_reset is not None and previous <= old_reset <= at:
                refill_at = old_reset
    return points[start:], refill_at


def _burn(points: list[_Point], refill_at: datetime | None, window_s: float) -> dict[str, Any]:
    """The rise since the reading nearest to one window ago; samples ten minutes apart never land on it exactly."""
    end = points[-1]
    spans = [(point, (end[0] - point[0]).total_seconds()) for point in points[:-1]]
    usable = [(point, span) for point, span in spans if 0.5 * window_s <= span <= 1.5 * window_s]
    if not usable:
        in_window = refill_at is not None and (end[0] - refill_at).total_seconds() <= window_s
        return {"pp_per_hour": None, "reason": "reset_in_window" if in_window else "no_baseline"}
    base, span = min(usable, key=lambda item: abs(item[1] - window_s))
    return {
        "pp_per_hour": round((end[1] - base[1]) * 3600.0 / span, 3),
        "reason": None,
        "window_start": base[0].astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "window_end": end[0].astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "span_s": round(span, 1),
    }


def pool_readings(
    budget: Mapping[str, Any], samples: list[dict[str, Any]], pools: list[str], *, now: datetime,
) -> dict[str, dict[str, Any]]:
    """Each pool's remaining percent, reading age and burn. A stale or unknown reading has no number at all."""
    out = {}
    for pool in pools:
        slot = POOL_HISTORY_SLOT[pool]
        live = quota_history._slot_fields(slot, "weekly", dict(budget), now)
        at, used = quota_history._moment(live["source_observed_at"]), live["used_percent"]
        state = live["status"]
        row: dict[str, Any] = {
            "reading_state": state, "read_at": live["source_observed_at"], "resets_at": live["resets_at"],
            "reading_age_s": None if at is None else round((now - at).total_seconds(), 1), "remaining_pct": None,
        }
        if state == "known" and at is not None and used is not None:
            points, refill_at = _points(samples, slot, (at, float(used), quota_history._moment(live["resets_at"])))
            row["remaining_pct"] = round(100.0 - used, 3)
            row["burn"] = {name: _burn(points, refill_at, seconds) for name, seconds in WINDOWS.items()}
        else:
            row["burn"] = _no_burn(f"reading_{state}")
        out[pool] = row
    return out


def _no_burn(reason: str) -> dict[str, dict[str, Any]]:
    return {name: {"pp_per_hour": None, "reason": reason} for name in WINDOWS}


# --- token counters -----------------------------------------------------------------------------------


class Counts(NamedTuple):
    """Tokens of one request or run. Input includes cache reads and output includes reasoning, so the total is
    input plus output and nothing else."""

    input: int | None
    uncached: int | None
    output: int | None
    reasoning: int | None

    @property
    def total(self) -> int | None:
        """Measured tokens: a lower bound while output is unknown, None without input."""
        return None if self.input is None else self.input + (self.output or 0)


_ZERO = Counts(0, 0, 0, 0)


def _combine(left: Counts, right: Counts, sign: int = 1) -> Counts:
    """Field by field; one unknown side leaves that field unknown."""
    return Counts(*(None if a is None or b is None else a + sign * b for a, b in zip(left, right, strict=True)))


def usage_counts(usage: object, harness: str) -> Counts | None:
    """One usage object under #2954's cache rules, or None when its input is not measured."""
    if not isinstance(usage, Mapping):
        return None
    known = normalize_usage(usage, harness=harness)
    if known.usage_unknown_reason == "unsupported_usage_shape":
        (fresh, cached, output), valid = model_stats_rows.tokens(usage)  # Cursor and OpenCode
        return Counts(fresh + cached, fresh, output, None) if valid else None
    if known.input_tokens is None or known.usage_status == "invalid":
        return None
    reasoning = usage.get({"codex": "reasoning_output_tokens", "agy": "thinking_tokens"}.get(harness, ""))
    if type(reasoning) is not int or reasoning < 0:
        reasoning = None
    return Counts(known.input_tokens, known.uncached_input_tokens, known.output_tokens, reasoning)


# --- a running task's session file --------------------------------------------------------------------


class _Request(NamedTuple):
    """One usage report: the running total itself (``key`` None), or one request to add to it."""

    counts: Counts
    at: datetime | None
    key: object = None


def _codex_request(event: dict[str, Any]) -> _Request | None:
    payload = event.get("payload")
    info = payload.get("info") if isinstance(payload, dict) and payload.get("type") == "token_count" else None
    counts = usage_counts(info.get("total_token_usage"), "codex") if isinstance(info, dict) else None
    return None if counts is None else _Request(counts, quota_history._moment(event.get("timestamp")))


def _claude_request(event: dict[str, Any]) -> _Request | None:
    """Subagent messages count: they draw on the same allowance. One message arrives as several events."""
    message = event.get("message")
    if event.get("type") != "assistant" or not isinstance(message, dict):
        return None
    counts = usage_counts(message.get("usage"), "claude")
    if counts is None or not isinstance(message.get("id"), str):
        return None
    # The stream repeats the output count of the message's first token; only the final result has the real one.
    return _Request(counts._replace(output=None), quota_history._moment(event.get("timestamp")), message["id"])


def _agy_request(event: dict[str, Any]) -> _Request | None:
    step = event.get("step_update")
    if event.get("event") != "step_update" or not isinstance(step, dict):
        return None
    counts = usage_counts(step.get("usage"), "agy")
    return None if counts is None else _Request(counts, None, (step.get("conversation_id"), step.get("step_index")))


_READERS: dict[str, tuple[bytes, Callable[[dict[str, Any]], _Request | None]]] = {
    "codex": (b'"token_count"', _codex_request),
    "claude": (b'"usage"', _claude_request),
    "agy": (b'"usage"', _agy_request),
}


@dataclass(slots=True)
class _Session:
    """What has been read of one task's session file, so each pass parses only the bytes appended since."""

    path: Path | None = None
    inode: tuple[int, int] | None = None
    offset: int = 0
    complete: bool = False
    total: Counts = _ZERO
    requests: dict[object, Counts] = field(default_factory=dict)
    points: list[tuple[datetime, Counts]] = field(default_factory=list)

    def read(self, harness: str, limit: int, now: datetime, *, not_before: datetime | None = None) -> int:
        """Read appended whole lines up to ``limit`` bytes; return the bytes read."""
        assert self.path is not None
        marker, parse = _READERS[harness]
        self.complete = False
        try:
            with self.path.open("rb") as handle:
                info = os.fstat(handle.fileno())
                inode = (info.st_dev, info.st_ino)
                if inode != self.inode or info.st_size < self.offset:
                    self.inode, self.offset, self.total = inode, 0, _ZERO
                    self.requests.clear()
                    self.points.clear()
                handle.seek(self.offset)
                start, written = self.offset, datetime.fromtimestamp(info.st_mtime, UTC)
                for line in _whole_lines(handle):
                    self.offset += len(line)
                    if marker in line and (request := _parse(line, parse)) is not None:
                        self._add(request, request.at or written)
                    if self.offset - start >= limit:
                        break
                else:
                    self.complete = True
            consumed = self.offset - start
        except FileNotFoundError:
            # A >1h run that settled and compressed to .gz inside the window is read through task_log_io.
            # When this session already read bytes from the live raw log, preserve its timestamped points
            # and skip the first self.offset decompressed bytes instead of discarding the baseline (#3859 F2).
            with task_log_io.open_task_log(
                self.path, max_bytes=self.offset + limit, allow_truncate=True, not_before=not_before,
            ) as stream:
                compressed_key = (-1, stream.mtime_ns)
                if self.inode == compressed_key:
                    self.complete = True
                    return 0
                written = datetime.fromtimestamp(stream.mtime_ns / 1_000_000_000, UTC)
                skip = self.offset
                short_stream = False
                while skip > 0:
                    discarded = stream.read(min(skip, _SKIP_CHUNK_BYTES))
                    if not discarded:
                        short_stream = True
                        break
                    skip -= len(discarded)
                if not short_stream:
                    start = self.offset
                    for line in _whole_lines(stream):
                        self.offset += len(line)
                        if marker in line and (request := _parse(line, parse)) is not None:
                            self._add(request, request.at or written)
                    self.complete = not stream.truncated
                    self.inode = compressed_key if self.complete else None
                    consumed = max(0, self.offset - start)
                else:
                    # Compressed log is shorter than prior raw offset (replaced/reused file): reset cleanly.
                    self.offset, self.total = 0, _ZERO
                    self.requests.clear()
                    self.points.clear()
                    with task_log_io.open_task_log(
                        self.path, max_bytes=limit, allow_truncate=True, not_before=not_before,
                    ) as fresh:
                        for line in _whole_lines(fresh):
                            self.offset += len(line)
                            if marker in line and (request := _parse(line, parse)) is not None:
                                self._add(request, request.at or written)
                        self.complete = not fresh.truncated
                        self.inode = compressed_key if self.complete else None
                        consumed = fresh.bytes_read
        horizon = now - 2 * _CONSUMER_WINDOW
        while len(self.points) > 1 and self.points[1][0] <= horizon:
            self.points.pop(0)
        return consumed

    def _add(self, request: _Request, at: datetime) -> None:
        if request.key is None:
            self.total = request.counts
        else:
            earlier = self.requests.get(request.key)
            change = request.counts if earlier is None else _combine(request.counts, earlier, -1)
            self.requests[request.key], self.total = request.counts, _combine(self.total, change)
        self.points.append((at, self.total))

    def before(self, moment: datetime) -> Counts | None:
        return next((counts for at, counts in reversed(self.points) if at <= moment), None)


def _whole_lines(handle: BinaryIO) -> Iterator[bytes]:
    """Complete lines only: a line still being written is read by the next pass."""
    while (line := handle.readline(_MAX_LINE_BYTES)).endswith(b"\n") or len(line) == _MAX_LINE_BYTES:
        yield line


def _parse(line: bytes, parse: Callable[[dict[str, Any]], _Request | None]) -> _Request | None:
    try:
        event = json_depth.loads(line, max_depth=512)
    except (ValueError, RecursionError):
        return None
    return parse(event) if isinstance(event, dict) else None


def _session_path(record: Mapping[str, Any], harness: str) -> Path | None:
    logs = record.get("log_paths")
    stdout = logs.get("stdout") if isinstance(logs, dict) else None
    if not isinstance(stdout, str):
        return None
    if harness != "codex":
        return Path(stdout)
    # ``codex exec --json`` reports usage only when the turn ends. Its first event names the thread, whose
    # rollout file in the account's home has the live counters.
    try:
        with task_log_io.open_task_log(
            Path(stdout),
            max_bytes=20 * 65536,  # not-a-parameter: 20 header lines * 64 KiB readline bound
            allow_truncate=True,
            not_before=task_log_io.run_not_before(record),
        ) as handle:
            head = [handle.readline(65536) for _ in range(20)]
        threads = {event.get("thread_id") for line in head if b'"thread.started"' in line
                   and isinstance(event := json_depth.loads(line, max_depth=32), dict)}
        thread = threads.pop() if len(threads) == 1 else None
        if not isinstance(thread, str):
            return None
        account = record.get("codex_account") or "sub"
        paths = codex_rollout_paths(thread, [codex_account_home(account)])
    except (CodexAccountRefused, OSError, ValueError, RecursionError):
        return None
    return paths[0] if len(paths) == 1 else None


class SessionReader:
    """The Monitor process's open sessions. One instance, one pass at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str], _Session] = {}

    def read_all(self, records: list[dict[str, Any]], now: datetime) -> dict[tuple[str, str], _Session]:
        with self._lock:
            kept: dict[tuple[str, str], _Session] = {}
            budget = _PASS_BYTES
            for record in records:
                harness = _harness(record)
                if harness not in _READERS:
                    continue
                session = self._sessions.get(_run(record)) or _Session()
                session.complete = False
                try:
                    session.path = session.path or _session_path(record, harness)
                    if session.path is not None and budget > 0:
                        budget -= session.read(harness, budget, now, not_before=task_log_io.run_not_before(record))
                except OSError:
                    session.path = None
                kept[_run(record)] = session
            self._sessions = kept
            return dict(kept)


SESSIONS = SessionReader()


# --- tasks --------------------------------------------------------------------------------------------


def _run(record: Mapping[str, Any]) -> tuple[str, str]:
    return str(record.get("task_id")), str(record.get("run_nonce"))


def _harness(record: Mapping[str, Any]) -> str:
    seat = normalize_seat(str(record.get("agent") or ""))
    return "agy" if seat == "gemini" else seat or "unknown"


def role_of(record: Mapping[str, Any]) -> str:
    if ORCHESTRATOR_KEY in record:
        return "coordinator"
    if review_typed(dict(record)):
        return "reviewer"
    return "reader" if record.get("mode") == "read-only" else "worker"


def lane_of(record: Mapping[str, Any]) -> str | None:
    """The coordinator stream a task belongs to: its own for a coordinator, its parent's for any other task."""
    try:
        lane = orchestrator_stream(record) or record.get("parent_stream")
    except ValueError:
        return None
    return lane if isinstance(lane, str) and _LANE_RE.fullmatch(lane) else None


def _in_window(record: Mapping[str, Any], start: datetime, now: datetime) -> bool:
    """Whether the run drew on its pool at some time after ``start``."""
    started = quota_history._moment(record.get("started_at"))
    if started is None or started > now:
        return False
    if record.get("status") in _ACTIVE:
        deadline = quota_history._number(record.get("hard_timeout")) or _DEFAULT_DEADLINE_S
        return (now - started).total_seconds() <= deadline + _DEADLINE_SLACK_S
    finished = quota_history._moment(record.get("finished_at"))
    return finished is not None and finished > start


def window_records(tasks_dir: Path, start: datetime, now: datetime) -> list[dict[str, Any]]:
    """Full records of every run active after ``start``, archived ones included: a task id dispatched again
    leaves its earlier run, perhaps on another account, in the archive."""
    batch = collector_task_batch(tasks_dir)
    if batch is not None:
        paths = [path for listing in batch.directories().values() for path, version in listing.files.items()
                 if isinstance(version.data, dict) and _in_window(version.data, start, now)]
    else:
        paths = []
        for path in iter_task_records(tasks_dir, include_archive=True):
            try:
                if path.parent.name == ARCHIVE_DIR_NAME and path.stat().st_mtime < start.timestamp():
                    continue
                listed = read_cached_task_record(path, tasks_dir=tasks_dir, display_unknown_schema=True, retain=False)
            except (OSError, ValueError):
                continue
            if listed is not None and _in_window(listed, start, now):
                paths.append(path)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for path in paths:
        try:
            # The collector's projection drops usage and log paths; only these few runs need the full record.
            record = read_listed_task_record(path, tasks_dir=tasks_dir)
        except (OSError, ValueError):
            continue
        if record is not None and _in_window(record, start, now) and (
                _run(record) not in found or record.get("status") not in _ACTIVE):
            found[_run(record)] = record
    return list(found.values())


def _usage(record: Mapping[str, Any], harness: str, session: _Session | None) -> tuple[str, str | None, Counts | None]:
    """The run's tokens so far: the settled record first, else its live session file."""
    if record.get("status") not in _ACTIVE:
        final = usage_counts(record.get("usage"), harness)
        return ("final", None, final) if final is not None else ("unavailable", "usage_missing", None)
    if harness not in _READERS:
        return "unavailable", "reported_only_at_settlement", None
    if session is None or session.path is None:
        return "unavailable", "session_log_unavailable", None
    if not session.complete:
        return "unavailable", "session_log_backlog", None
    if not session.points:
        return "unavailable", "no_usage_yet", None
    return "incremental", None, session.total


def _last_hour(
    record: Mapping[str, Any], counts: Counts, session: _Session | None, start: datetime, now: datetime,
) -> tuple[int | None, bool]:
    """Tokens the run used after ``start``, and whether that is an estimate.

    A run that began inside the hour used all of them. For a longer one the session file says how many it had
    used by ``start``; without that (no file, or AGY, whose events carry no time, before an hour of watching)
    its total is spread evenly over its running time.
    """
    total, started = counts.total, quota_history._moment(record.get("started_at"))
    if total is None or started is None:
        return None, False
    if started >= start:
        return total, False
    before = session.before(start) if session is not None and session.complete else None
    if before is not None and before.total is not None:
        # A settled Claude run reports output its stream never did; compare input with input.
        baseline, reached = before, counts
        if before.output is None:
            reached = counts._replace(output=None)
        if (used := (reached.total or 0) - (baseline.total or 0)) >= 0:
            return used, False
    end = now if record.get("status") in _ACTIVE else quota_history._moment(record.get("finished_at")) or now
    ran = (end - started).total_seconds()
    return (round(total * max(0.0, (end - start).total_seconds()) / ran) if ran > 0 else total), True


def task_rows(
    records: list[dict[str, Any]], sessions: Mapping[tuple[str, str], _Session],
    pool_of: Callable[[str, dict[str, Any]], str | None], *, now: datetime,
) -> list[dict[str, Any]]:
    """One row per run that draws on a subscription pool. API-key and unattributed runs draw on none."""
    start = now - _CONSUMER_WINDOW
    try:
        repos: Mapping[str, Any] = telemetry_reader.scoped_repos(emit.load_fleet_repos())  # type: ignore[arg-type]
    except Exception:  # an unreadable registry proves nothing public
        repos = {}
    rows = []
    for record in records:
        pool = pool_of(normalize_seat(str(record.get("agent") or "")) or "unknown", record)
        if pool not in POOL_HISTORY_SLOT:
            continue
        harness, session = _harness(record), sessions.get(_run(record))
        state, reason, counts = _usage(record, harness, session)
        tokens, estimated = (None, False) if counts is None else _last_hour(record, counts, session, start, now)
        rows.append({
            "task_id": record["task_id"], "run_nonce": record.get("run_nonce"),
            "public": emit.record_visibility(record, repos) == emit.PUBLIC,
            "pool": pool, "account": account_of(pool), "harness": harness,
            "model": model_stats_rows.concrete_model(record), "role": role_of(record), "lane": lane_of(record),
            "running": record.get("status") in _ACTIVE, "usage_state": state, "usage_reason": reason,
            **dict(zip(TOKEN_FIELDS, counts or (None,) * 4, strict=True)),
            "last_hour_tokens": tokens, "estimated": estimated,
            "lower_bound": counts is not None and counts.output is None,
        })
    rows.sort(key=lambda row: (-(row["last_hour_tokens"] or 0), row["task_id"]))
    return rows


def account_of(pool: str) -> str | None:
    """The public label of a pool's account, ``a`` or ``b``; Grok has one unnamed account."""
    if pool == "grok":
        return None
    return "b" if pool.endswith(":b") else "a"


def _consumers(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A pool's heaviest tasks of the last hour; ``rows`` are sorted. Unmeasured runs are counted, not hidden."""
    measured = [row for row in rows if row["last_hour_tokens"] is not None]
    total = sum(row["last_hour_tokens"] for row in measured)
    top = [row for row in measured if row["last_hour_tokens"] > 0][:TOP_CONSUMERS]
    return {
        "measured_tasks": len(measured), "unmeasured_tasks": len(rows) - len(measured), "last_hour_tokens": total,
        "top_consumers": [{
            **{key: row[key] for key in (
                "task_id", "public", "harness", "model", "role", "lane", "last_hour_tokens", "estimated", "lower_bound",
            )}, "share_pct": round(100.0 * row["last_hour_tokens"] / total, 1),
        } for row in top],
    }


def _task_overlap_s(record: Mapping[str, Any], start: datetime, end: datetime, now: datetime) -> float:
    """Seconds ``record`` was active inside ``[start, end]``, or 0.0 when disjoint, dead, or invalid."""
    if end <= start:
        return 0.0
    started = quota_history._moment(record.get("started_at"))
    if started is None or started > now:
        return 0.0
    finished: datetime | None
    if record.get("status") in _ACTIVE:
        deadline = quota_history._number(record.get("hard_timeout")) or _DEFAULT_DEADLINE_S
        if (now - started).total_seconds() > deadline + _DEADLINE_SLACK_S:
            return 0.0
        finished = now
    else:
        finished = quota_history._moment(record.get("finished_at"))
        if finished is None or finished <= started:
            return 0.0
    overlap_start = max(started, start)
    overlap_end = min(finished, end)
    return max(0.0, (overlap_end - overlap_start).total_seconds())


# --- one result for the page, the exporter and the alerts ---------------------------------------------


def collect(
    budget: Mapping[str, Any], tasks_dir: Path, pool_of: Callable[[str, dict[str, Any]], str | None],
    *, now: datetime | None = None, history_path: Path | None = None, sessions: SessionReader | None = None,
) -> dict[str, Any]:
    """Burn and consumers of every pool the routing budget lists. One failed half leaves the other readable."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    pools = [pool for pool in panel_values.mapping(budget.get("pools")) if pool in POOL_HISTORY_SLOT]
    try:  # a window's baseline lies at most one and a half windows before a reading that is itself minutes old
        samples = quota_history.load_since(history_path or quota_history.default_path(),
                                           now - timedelta(seconds=2 * max(WINDOWS.values())))
    except OSError:
        samples = []
    result = pool_readings(budget, samples, pools, now=now)
    consumer_start = now - _CONSUMER_WINDOW
    burn_windows: dict[str, tuple[datetime, datetime]] = {}
    for pool, reading in result.items():
        if reading.get("reading_state") != "known":
            continue
        burn_1h = panel_values.mapping(panel_values.mapping(reading.get("burn")).get("1h"))
        w_start = quota_history._moment(burn_1h.get("window_start"))
        w_end = quota_history._moment(burn_1h.get("window_end"))
        if w_start is not None and w_end is not None and w_end > w_start:
            burn_windows[pool] = (w_start, w_end)
        else:
            burn_windows[pool] = (consumer_start, now)
    records_start = min((consumer_start, *(ws for ws, _ in burn_windows.values())))
    rows: list[dict[str, Any]] | None
    records_by_pool: dict[str, list[dict[str, Any]]] | None
    try:
        all_records = window_records(tasks_dir, records_start, now)
        records = [record for record in all_records if _in_window(record, consumer_start, now)]
        # A run that settled and began inside the hour is measured by its record alone.
        live = [record for record in records if record.get("status") in _ACTIVE
                or (quota_history._moment(record.get("started_at")) or now) < consumer_start]
        rows = task_rows(records, (sessions or SESSIONS).read_all(live, now), pool_of, now=now)
        records_by_pool = {}
        for record in all_records:
            rec_pool = pool_of(normalize_seat(str(record.get("agent") or "")) or "unknown", record)
            if rec_pool is not None and rec_pool in POOL_HISTORY_SLOT:
                records_by_pool.setdefault(rec_pool, []).append(record)
    except Exception as exc:  # the page must still show burn; unknown consumers are None, never an empty list
        _LOG.warning("pool consumers unreadable: %s", type(exc).__name__)
        rows = None
        records_by_pool = None
    for pool, reading in result.items():
        reading["consumers"] = None if rows is None else _consumers([row for row in rows if row["pool"] == pool])
        if records_by_pool is None or pool not in burn_windows:
            reading["avg_workers_1h"] = None
        else:
            w_start, w_end = burn_windows[pool]
            span_s = (w_end - w_start).total_seconds()
            overlap_s = sum(_task_overlap_s(record, w_start, w_end, now) for record in records_by_pool.get(pool, ()))
            reading["avg_workers_1h"] = overlap_s / span_s if span_s > 0 else None
    return {"pools": result, "tasks": (rows or [])[:_MAX_TASK_ROWS]}


def aged(result: object, age_s: float) -> dict[str, Any]:
    """A stored result served ``age_s`` later: past the reading bound its numbers are withdrawn, not repeated."""
    stored = panel_values.mapping(result)
    expired = age_s > quota_history.ROUTING_BUDGET_MAX_AGE_S
    pools = {}
    for pool, row in panel_values.mapping(stored.get("pools")).items():
        age = panel_values.number(row.get("reading_age_s"))
        pools[pool] = _row_at_age(row, None if age is None else age + age_s, expired=expired)
    return {"pools": pools, "tasks": [] if expired else stored.get("tasks") or []}


def _row_at_age(row: Mapping[str, Any], age: float | None, *, expired: bool) -> dict[str, Any]:
    served = {**row, "reading_age_s": None if age is None else round(age, 1)}
    went_stale = row.get("reading_state") == "known" and (
        expired or age is None or not 0 <= age <= quota_history.ROUTING_BUDGET_MAX_AGE_S)
    if went_stale:
        served.update(reading_state="stale", remaining_pct=None, burn=_no_burn("reading_stale"))
    if expired:
        served["consumers"] = None
    if (went_stale or expired) and "avg_workers_1h" in row:  # ``public_view`` omits this internal key
        served["avg_workers_1h"] = None
    return served


def serve_rows(budget: Mapping[str, Any], *, named: bool, now: float, expired: bool = False) -> None:
    """Bring ``measured_burn`` in a projected routing budget up to the moment and the caller it is served to.

    The age comes from the reading's own time: a stored copy was already aged once when it was collected.
    Only a trusted loopback caller gets task names and lanes (``named``). A stored copy outlives the GitHub
    reading that showed a repository public, so no other caller is given a name that would need revoking.
    """
    for pool_row in panel_values.mapping(budget.get("pools")).values():
        burn = pool_row.get("measured_burn") if isinstance(pool_row, dict) else None
        if not isinstance(burn, dict):
            continue
        read_at = quota_history._moment(burn.get("read_at"))
        age = None if read_at is None else now - read_at.timestamp()
        pool_row["measured_burn"] = served = _row_at_age(burn, age, expired=expired)
        if not named and isinstance(consumers := served.get("consumers"), dict):
            served["consumers"] = {**consumers, "top_consumers": [
                {**item, "task": PRIVATE_TASK, "lane": None}
                for item in panel_values.rows(consumers.get("top_consumers"), TOP_CONSUMERS)]}


def public_view(result: object) -> dict[str, Any]:
    """The HTTP projection: named fields only, and no name or lane for a task not proven public."""
    out = {}
    for pool, raw in panel_values.mapping(panel_values.mapping(result).get("pools")).items():
        if pool not in POOL_HISTORY_SLOT:
            continue
        row = panel_values.mapping(raw)
        burns, consumers = panel_values.mapping(row.get("burn")), panel_values.mapping(row.get("consumers"))
        out[pool] = {
            **{key: panel_values.number(row.get(key)) for key in ("remaining_pct", "reading_age_s")},
            **{key: panel_values.timestamp(row.get(key)) for key in ("read_at", "resets_at")},
            "reading_state": panel_values.choice(row.get("reading_state"), READING_STATES, "unknown"),
            "burn": {name: {
                "pp_per_hour": panel_values.number(panel_values.mapping(burns.get(name)).get("pp_per_hour")),
                "reason": panel_values.choice(panel_values.mapping(burns.get(name)).get("reason"), BURN_REASONS),
            } for name in WINDOWS},
            "consumers": None if not consumers else {
                **{key: panel_values.number(consumers.get(key))
                   for key in ("measured_tasks", "unmeasured_tasks", "last_hour_tokens")},
                "top_consumers": [_public_consumer(item)
                                  for item in panel_values.rows(consumers.get("top_consumers"), TOP_CONSUMERS)],
            },
        }
    return out


def _public_consumer(row: Mapping[str, Any]) -> dict[str, Any]:
    task, lane, named = row.get("task_id"), row.get("lane"), row.get("public") is True
    return {
        "task": task if named and isinstance(task, str) and _TASK_ID_RE.fullmatch(task) else PRIVATE_TASK,
        "lane": lane if named and isinstance(lane, str) and _LANE_RE.fullmatch(lane) else None,
        "harness": panel_values.choice(row.get("harness"), panel_values.AGENTS),
        "model": panel_values.model(row.get("model")),
        "role": panel_values.choice(row.get("role"), ROLES),
        "share_pct": panel_values.number(row.get("share_pct")),
        "last_hour_tokens": panel_values.number(row.get("last_hour_tokens")),
        "estimated": row.get("estimated") is True, "lower_bound": row.get("lower_bound") is True,
    }


def metric_families(result: object, *, tasks: bool) -> Iterator[GaugeMetricFamily]:
    """Prometheus families of one aged result. An unknown number is an absent sample beside an explicit state.

    ``tasks`` adds the per-task series, which name private tasks and so belong only to the loopback scrape.
    """
    prefix, rows = "monitor_pool_burn_", panel_values.mapping(panel_values.mapping(result).get("pools"))
    state = GaugeMetricFamily(prefix + "reading_state", "1 for the state of the pool's weekly reading.",
                              labels=("pool", "state"))
    remaining = GaugeMetricFamily(prefix + "remaining_pct", "Weekly allowance left, in percent.", labels=("pool",))
    age = GaugeMetricFamily(prefix + "reading_age_seconds", "Age of the pool's weekly reading.", labels=("pool",))
    rate = GaugeMetricFamily(prefix + "pp_per_hour", "Allowance burned, in percentage points per hour.",
                             labels=("pool", "window"))
    known = GaugeMetricFamily(prefix + "known", "1 when the window's burn is measured, 0 when it is unknown.",
                              labels=("pool", "window"))
    for pool in POOL_HISTORY_SLOT:
        row = panel_values.mapping(rows.get(pool))
        current = panel_values.choice(row.get("reading_state"), READING_STATES, "unknown")
        for name in READING_STATES:
            state.add_metric((pool, name), float(name == current))
        for family, key in ((remaining, "remaining_pct"), (age, "reading_age_s")):
            if (value := panel_values.number(row.get(key))) is not None:
                family.add_metric((pool,), value)
        for name in WINDOWS:
            burn = panel_values.number(panel_values.mapping(
                panel_values.mapping(row.get("burn")).get(name)).get("pp_per_hour"))
            known.add_metric((pool, name), float(burn is not None))
            if burn is not None:
                rate.add_metric((pool, name), burn)
    yield from (state, remaining, age, rate, known)
    if not tasks:
        return
    labels = ("task", "run", "pool", "account", "model", "role", "lane", "harness")
    tokens = GaugeMetricFamily("monitor_task_tokens", "Tokens of a run so far. Input includes cache reads; output "
                               "includes reasoning.", labels=(*labels, "kind"))
    hour = GaugeMetricFamily("monitor_task_last_hour_tokens", "Input and output tokens of a run in the last hour.",
                             labels=(*labels, "estimated"))
    usage = GaugeMetricFamily("monitor_task_usage_state", "1 for how a run's usage is known; unavailable says why.",
                              labels=(*labels, "state", "reason"))
    for row in panel_values.rows(panel_values.mapping(result).get("tasks"), _MAX_TASK_ROWS):
        who = (str(row["task_id"]), str(row["run_nonce"])[:8], row["pool"], row["account"] or "none", row["model"],
               row["role"], row["lane"] or "none", row["harness"])
        usage.add_metric((*who, row["usage_state"], row["usage_reason"] or "none"), 1.0)
        for key in TOKEN_FIELDS:
            if row[key] is not None:
                tokens.add_metric((*who, key.removesuffix("_tokens")), row[key])
        if row["last_hour_tokens"] is not None:
            hour.add_metric((*who, str(row["estimated"]).lower()), row["last_hour_tokens"])
    yield from (tokens, hour, usage)


def attributed_costs(
    history: list[tuple[float, float, float]], runs: Mapping[str, dict[str, Any]],
) -> dict[str, float]:
    """Allocate each disjoint meter interval once, by the tokens consumed inside it.

    History contains (read time, remaining, reset). Like _last_hour without a session
    trace, prorate a settled run's tokens by its overlap. Defer intervals with live or
    unmeasured consumers. Exclude incomplete runs from training, including reset crossings.
    A run spanning two intervals contributes to both denominators, even when incomplete.
    """
    if len(history) < 2:
        return {}
    totals: dict[str, float] = {}
    incomplete = {key for key, run in runs.items()
                  if run["start"] < history[0][0] or (run["end"] or math.inf) > history[-1][0]}
    for (start, before, reset), (end, after, next_reset) in itertools.pairwise(history):
        weights = {}
        valid = end > start and before >= after and reset == next_reset
        for key, run in runs.items():
            stop = run["end"] or math.inf
            overlap = min(stop, end) - max(run["start"], start)
            if overlap <= 0:
                continue
            if run["tokens"] is None or run["end"] is None:
                valid = False
            weights[key] = (run["tokens"] or 0) * overlap / (stop - run["start"])
        if not valid:
            incomplete.update(weights)
            continue
        total = sum(weights.values())
        if total > 0:
            for key, weight in weights.items():
                if weight > 0:
                    totals[key] = totals.get(key, 0.0) + (before - after) * weight / total
    return {key: value for key, value in totals.items() if key not in incomplete}
